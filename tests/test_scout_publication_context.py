"""Publication hints are bounded, read-only and do not decide candidate quality."""

import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import kimi_scout as scout
import kimi_scout_research as research
import scout_owner_note as note_writer
import scout_publication_context as memory


class PublicationContextTests(unittest.TestCase):
    def test_issue_advice_reaches_unrelated_companion_without_inventing_coverage(self):
        issue = f"https://github.com/{self.repo}/issues/12"
        note = self.note(evidence_url=issue + "#issuecomment-123")
        note_writer.write_indexed_note(self.root, note)
        path = memory.owner_note_index_path(self.root)
        before = path.read_bytes()
        sources = [{"url": self.source["url"].replace("subject.py", "companion.py")},
                   {"url": issue}]
        context = memory.owner_deferral_context(self.root, self.repo, sources)
        self.assertIsNotNone(context)
        item, = context["items"]
        self.assertEqual(item["reason"], note["reason"])
        self.assertEqual(item["issue_url"], issue)
        self.assertEqual(item["match_basis"], "same_issue")
        self.assertEqual(item["source_paths"], ["src/subject.py"])
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse((self.root / "delivery").exists())

    def test_issue_advice_requires_exact_same_repository_issue_identity(self):
        issue = f"https://github.com/{self.repo}/issues/12"
        self.write_notes([self.note(evidence_url=issue + "#issuecomment-123")])
        for url in (issue, issue.upper().replace("HTTPS://GITHUB.COM", "https://github.com")
                    .replace("/ISSUES/", "/issues/"), issue + "#issuecomment-456"):
            with self.subTest(url=url):
                self.assertIsNotNone(memory.owner_deferral_context(
                    self.root, self.repo, [{"url": url}]))
        for url in (issue + "3", issue + "?page=1", issue + "/", issue + "#other",
                    issue.replace("/issues/", "/pull/"),
                    issue.replace(self.repo, "other/project"),
                    issue.replace("github.com", "github.com.evil.test"),
                    issue.replace("https:", "http:"), "https://[malformed"):
            with self.subTest(url=url):
                self.assertIsNone(memory.owner_deferral_context(
                    self.root, self.repo, [{"url": url}]))

    def test_issue_fallback_keeps_same_file_advice_first(self):
        issue = f"https://github.com/{self.repo}/issues/12"
        self.write_notes([self.note(), self.note(
            source_url=self.source["url"].replace("subject.py", "elsewhere.py"),
            prior_hypothesis="Different issue mechanism", evidence_url=issue)])
        context = memory.owner_deferral_context(
            self.root, self.repo, [self.source, {"url": issue}])
        self.assertEqual(len(context["items"]), 2)
        item, issue_item = context["items"]
        self.assertEqual(item["source_paths"], ["src/subject.py"])
        self.assertNotIn("match_basis", item)
        self.assertNotIn("issue_url", item)
        self.assertEqual(issue_item["issue_url"], issue)
        self.assertEqual(issue_item["match_basis"], "same_issue")

    def test_two_file_notes_cannot_hide_explicit_issue_repair(self):
        issue = f"https://github.com/{self.repo}/issues/12"
        self.write_notes([self.note(prior_hypothesis="Config shape context",
                                    reason="Reviewed config shape contract"),
                          self.note(prior_hypothesis="Config tokenizer context",
                                    reason="Reviewed tokenizer selection contract")])
        repair = self.note(
            source_url=self.source["url"].replace("subject.py", "graph.py"),
            prior_hypothesis="Graph capture issue12 repaired",
            evidence_url=issue + "#issuecomment-123")
        note_writer.write_indexed_note(self.root, repair)
        index = memory.owner_note_index_path(self.root)
        before = index.read_bytes()
        context = memory.owner_deferral_context(
            self.root, self.repo, [self.source, {"url": issue}],
            prior_analysis=json.dumps({"title": "Config tokenizer context"}))
        self.assertEqual(len(context["items"]), 2)
        self.assertEqual(context["items"][0]["prior_hypothesis"], "Config tokenizer context")
        self.assertEqual(context["items"][1]["prior_hypothesis"], repair["prior_hypothesis"])
        self.assertEqual(context["items"][1]["source_paths"], ["src/graph.py"])
        self.assertEqual(context["items"][1]["issue_url"], issue)
        self.assertEqual(index.read_bytes(), before)
        self.assertFalse((self.root / "delivery").exists())

    def test_already_visible_issue_note_needs_no_extra_lookup_or_duplicate(self):
        issue = f"https://github.com/{self.repo}/issues/12"
        self.write_notes([self.note(evidence_url=issue)])
        with mock.patch.object(memory, "owner_note_rows", wraps=memory.owner_note_rows) as read:
            context = memory.owner_deferral_context(
                self.root, self.repo, [self.source, {"url": issue}])
        self.assertEqual(len(context["items"]), 1)
        self.assertEqual(read.call_count, 1)

    def test_source_only_notes_do_not_add_issue_lookup(self):
        self.write_notes([self.note()])
        with mock.patch.object(memory, "owner_note_rows", wraps=memory.owner_note_rows) as read:
            context = self.deferrals()
        self.assertEqual(len(context["items"]), 1)
        self.assertEqual(read.call_count, 1)

    def test_issue_fallback_finds_older_indexed_advice_without_increasing_output(self):
        issue = f"https://github.com/{self.repo}/issues/12"
        note_writer.write_indexed_note(self.root, self.note(evidence_url=issue))
        for i in range(25):
            note_writer.write_indexed_note(self.root, self.note(
                source_url=self.source["url"].replace("subject.py", f"other{i}.py"),
                evidence_url=f"https://github.com/{self.repo}/issues/{100 + i}"))
        index = memory.owner_note_index_path(self.root)
        before = index.read_bytes()
        context = memory.owner_deferral_context(self.root, self.repo, [{"url": issue}])
        self.assertIsNotNone(context)
        item, = context['items']
        self.assertEqual(item['issue_url'], issue)
        self.assertEqual(item['reason'], self.note()['reason'])
        self.assertEqual(index.read_bytes(), before)
        self.assertIsNotNone(self.deferrals())  # Existing path-scoped lookup survives.

    def test_issue_fallback_does_not_infer_association_from_reason_prose(self):
        issue = f"https://github.com/{self.repo}/issues/12"
        note_writer.write_indexed_note(self.root, self.note(
            reason="Issue12 is mentioned but this evidence is source-only"))
        self.assertIsNone(memory.owner_deferral_context(
            self.root, self.repo, [{"url": issue}]))

    def test_issue_advice_preserves_owner_rejection_and_reassesses_not_no_bug(self):
        self.initialize()
        issue = f"https://github.com/{self.repo}/issues/12"
        self.add(1, "", state="NO_BUG", result=json.dumps({"owner_rejection": {
            "reason": "Old explanation bypassed a supported caller",
            "evidence_url": issue + "#issuecomment-123",
        }}))
        before = self.path.read_bytes()
        context = memory.owner_deferral_context(self.root, self.repo, [{"url": issue}])
        self.assertIsNotNone(context)
        self.assertEqual(context["items"][0]["reopen_when"], memory.REJECTION_REOPEN)
        self.assertIn("not a no-bug verdict", context["caution"])
        self.assertEqual(self.path.read_bytes(), before)

    def test_explicit_owner_rejection_reminds_reassessment_not_current_no_bug(self):
        self.initialize()
        self.add(1, "", state="NO_BUG", result=json.dumps({"owner_rejection": {
            "reason": "That explanation bypassed a supported caller guard",
            "evidence_url": f"https://github.com/{self.repo}/issues/12",
        }}))
        context = self.deferrals()
        self.assertEqual(context["items"][0]["reopen_when"], memory.REJECTION_REOPEN)
        self.assertIn("not a no-bug verdict", context["caution"])
        self.assertEqual(context["items"][0]["reason"],
                         "That explanation bypassed a supported caller guard")

    def test_delivery_blob_advice_does_not_follow_environment_companion(self):
        self.initialize()
        companion = {"url": self.source["url"].replace("src/subject.py", "collect_env.py")}
        self.defer(1, source=companion)
        before = self.path.read_bytes()
        self.assertIsNone(memory.owner_deferral_context(
            self.root, self.repo, [companion]))
        self.assertEqual(self.path.read_bytes(), before)

    def test_delivery_blob_advice_follows_actual_reviewed_file(self):
        self.initialize()
        companion = {"url": self.source["url"].replace("src/subject.py", "collect_env.py")}
        self.defer(1, source=companion)
        before = self.path.read_bytes()
        context = self.deferrals()
        self.assertIsNotNone(context)
        self.assertEqual(context["items"][0]["source_paths"], ["src/subject.py"])
        self.assertEqual(self.path.read_bytes(), before)

    def test_explicit_note_preserves_owner_declared_cross_file_scope(self):
        companion = {"url": self.source["url"].replace("subject.py", "companion.py")}
        self.write_notes([self.note(source_url=companion["url"])])
        context = memory.owner_deferral_context(self.root, self.repo, [companion])
        self.assertEqual(context["items"][0]["source_paths"], ["src/companion.py"])
        self.assertIsNone(self.deferrals())

    def test_delivery_commit_only_advice_keeps_original_scope(self):
        self.initialize()
        self.defer(1, evidence_url=f"https://github.com/{self.repo}/commit/{'a' * 40}")
        self.assertIsNotNone(self.deferrals())

    def test_raw_model_no_bug_or_disposition_in_wrong_state_is_not_owner_evidence(self):
        self.initialize()
        for i, record in enumerate((
            {"decision": "reject", "reason": "Model thinks no bug"},
            {"owner_disposition": {"reason": "Wrong state", "reopen_when": "Changed source",
                                   "evidence_url": f"https://github.com/{self.repo}/issues/12"}},
        )):
            self.add(i, "", state="NO_BUG", result=json.dumps(record))
        self.assertIsNone(self.deferrals())

    def test_owner_rejection_cannot_export_private_or_foreign_evidence(self):
        self.initialize()
        for i, rejection in enumerate((
            {"reason": "Read D:/private/log", "evidence_url": f"https://github.com/{self.repo}/issues/12"},
            {"reason": "Foreign source", "evidence_url": "https://github.com/other/project/issues/12"},
        )):
            self.add(i, "", state="NO_BUG", result=json.dumps({"owner_rejection": rejection}))
        before = self.path.read_bytes()
        self.assertIsNone(self.deferrals())
        self.assertEqual(self.path.read_bytes(), before)

    def test_indexed_feedback_reaches_new_packets_without_replaying_old_source(self):
        scout.initialize(self.root)
        config = self.root / "config.json"
        config.write_text(json.dumps({
            "objective": "test", "queue_target": 8, "source_windows": 2,
            "repos": [{"repo": self.repo, "question": "test", "source_prefixes": ["src/"]}],
        }), encoding="utf-8")
        producer = research.ResearchProducer(self.root, config, context=object())
        spec = producer.config["repos"][0]
        self.assertTrue(producer.emit("before", spec, [self.source], "source_audit"))
        note = {
            "repo": self.repo, "prior_hypothesis": "ImageProcessor checkpoint stats",
            "source_url": self.source["url"], "reason": "Matched native pair, limited scope",
            "reopen_when": "A new supported caller or changed source contract",
            "evidence_url": f"https://github.com/{self.repo}/issues/12",
        }
        note_writer.write_indexed_note(self.root, note)
        for i in range(25):
            note_writer.write_indexed_note(self.root, {
                **note, "source_url": self.source["url"].replace("subject.py", f"other{i}.py")})
        self.assertFalse(producer.emit("same", spec, [self.source], "source_audit"))
        newer = {**self.source, "text": "1: new supported caller"}
        self.assertTrue(producer.emit("new", spec, [newer], "source_audit"))
        with scout.connect(self.root) as db:
            packets = [json.loads(row[0]) for row in
                       db.execute("SELECT packet FROM jobs ORDER BY created,id")]
        self.assertEqual(len(packets), 2)
        self.assertNotIn("owner_deferrals", packets[0])
        self.assertEqual(packets[1]["sources"], [newer])
        self.assertEqual(packets[1]["owner_deferrals"]["items"][0]["reason"], note["reason"])
        self.assertFalse((self.root / "delivery").exists())

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.repo = "public/project"
        self.source = {
            "url": f"https://raw.githubusercontent.com/{self.repo}/{'a' * 40}/src/subject.py",
            "text": "1: primary source",
        }
        self.path = self.root / "delivery" / "delivery.sqlite"

    def initialize(self):
        self.path.parent.mkdir(exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "CREATE TABLE delivery(id,repo,title,state,updated_at,result,payload)"
            )

    def add(
        self,
        id,
        url,
        *,
        repo=None,
        state="PR_OPEN",
        source=None,
        result=None,
        payload=None,
    ):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "INSERT INTO delivery VALUES(?,?,?,?,?,?,?)",
                (
                    id,
                    repo or self.repo,
                    "untrusted hypothesis " + "x" * 300,
                    state,
                    id,
                    result if result is not None else json.dumps({"pr": {"url": url}}),
                    payload
                    if payload is not None
                    else json.dumps({"packet": {"sources": [source or self.source]}}),
                ),
            )

    def read(self, sources=None):
        return memory.publication_context(
            self.root, self.repo, sources or [self.source]
        )

    def defer(self, id, *, source=None, **changes):
        record = {
            "reason": "Old contract lacks a supported caller",
            "reopen_when": "Show a supported caller or distinct new defect",
            "evidence_url": f"https://github.com/{self.repo}/blob/{'a' * 40}/src/subject.py",
            **changes,
        }
        self.add(
            id,
            "",
            state="OWNER_PARKED",
            source=source,
            result=json.dumps(
                {"owner_disposition": record, "private_log": "x" * 200000}
            ),
        )

    def deferrals(self):
        return memory.owner_deferral_context(self.root, self.repo, [self.source])

    def note(self, **changes):
        return {
            "repo": self.repo,
            "prior_hypothesis": "Wrapper drops a field",
            "source_url": self.source["url"],
            "reason": "The producer uses another constructor",
            "reopen_when": "Show a supported consumer of this helper",
            "evidence_url": f"https://github.com/{self.repo}/blob/{'a' * 40}/src/subject.py",
            **changes,
        }

    def write_notes(self, notes):
        path = self.root / "owner-source-notes.json"
        path.write_text(json.dumps(notes), encoding="utf-8")
        return path

    def write_repository_notes(self, notes):
        path = self.root / "owner-source-notes" / "public%2Fproject.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(notes), encoding="utf-8")
        return path

    def test_repository_notes_survive_oversized_legacy_without_mutation(self):
        path = self.write_repository_notes([self.note()])
        legacy = self.write_notes([])
        legacy.write_bytes(b" " * (memory.OWNER_NOTE_LIMIT_BYTES + 1))
        before = {p: p.read_bytes() for p in (path, legacy)}
        result = self.deferrals()
        self.assertIsNotNone(result)
        self.assertEqual(result["items"][0]["reason"], self.note()["reason"])
        self.assertIn("Never reject", result["caution"])
        self.assertFalse(self.path.parent.exists())
        self.assertEqual({p: p.read_bytes() for p in before}, before)

    def test_source_memory_keeps_latest_24_distinct_valid_notes(self):
        notes = [self.note(reason=f"Public audit {i}") for i in range(40)]
        self.write_notes(notes)
        self.write_repository_notes(
            [
                notes[-1],
                notes[-1],
                None,
                self.note(repo="other/project"),
                self.note(reason="Read D:/private/run.json"),
                self.note(source_url=self.source["url"].replace("a" * 40, "main")),
                self.note(evidence_url="https://github.com/other/project/pull/1"),
            ]
        )
        rows = memory.owner_note_rows(self.root, self.repo)
        self.assertEqual(len(rows), 24)
        self.assertEqual(
            [json.loads(row[1])["reason"] for row in rows],
            [f"Public audit {i}" for i in range(39, 15, -1)],
        )

    def test_source_repository_copy_takes_precedence_over_legacy(self):
        self.write_notes([self.note()])
        self.write_repository_notes(
            [self.note(prior_hypothesis="Reviewed updated hypothesis")]
        )
        rows = memory.owner_note_rows(self.root, self.repo)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], "Reviewed updated hypothesis")

    def test_bad_repository_file_does_not_erase_legacy_advice(self):
        self.write_notes([self.note()])
        path = self.write_repository_notes([])
        for value in (
            "invalid",
            "null",
            "[" * 2000,
            " " * (memory.OWNER_NOTE_LIMIT_BYTES + 1),
            json.dumps([self.note(private_log="not public")]),
        ):
            with self.subTest(value=value[:30]):
                path.write_text(value, encoding="utf-8")
                self.assertEqual(len(memory.owner_note_rows(self.root, self.repo)), 1)
                self.assertEqual(
                    self.deferrals()["items"][0]["reason"], self.note()["reason"]
                )

    def test_source_repository_filename_is_literal_and_case_normalized(self):
        path = memory.owner_source_note_path(self.root, "Public/Project")
        self.assertEqual(path.name, "public%2Fproject.json")
        self.assertEqual(path.parent, self.root / "owner-source-notes")
        for repo in (
            None,
            "../escape",
            "public/..",
            "./project",
            "a/b/c",
            "a%2Fb/c",
            "a\\b/c",
        ):
            with self.subTest(repo=repo):
                self.assertIsNone(memory.owner_source_note_path(self.root, repo))
                self.assertEqual(memory.owner_note_rows(self.root, repo), [])

    def test_source_memory_reads_no_other_repository_files(self):
        self.write_repository_notes([self.note()])
        unrelated = self.root / "owner-source-notes" / "unrelated%2Frepo.json"
        unrelated.write_text("not json", encoding="utf-8")
        with (
            mock.patch.object(
                Path, "glob", side_effect=AssertionError("No directory scan")
            ),
            mock.patch.object(
                Path, "iterdir", side_effect=AssertionError("No directory scan")
            ),
        ):
            self.assertEqual(len(memory.owner_note_rows(self.root, self.repo)), 1)
        self.assertEqual(unrelated.read_text(encoding="utf-8"), "not json")

    def test_linked_source_memory_is_optional_and_never_opened(self):
        path = self.write_repository_notes([self.note()])
        with (
            mock.patch.object(Path, "is_symlink", return_value=True),
            mock.patch.object(
                Path, "open", side_effect=AssertionError("Do not follow links")
            ),
        ):
            self.assertEqual(memory.read_owner_notes(path), [])

    def test_source_notes_work_without_creating_a_delivery_record(self):
        path = self.write_notes([self.note()])
        before = path.read_bytes()
        result = self.deferrals()
        self.assertEqual(result["items"][0]["reason"], self.note()["reason"])
        self.assertIn("Never reject", result["caution"])
        self.assertFalse(self.path.parent.exists())
        self.assertEqual(path.read_bytes(), before)

    def test_advice_retains_recorded_revision_for_changed_source(self):
        note = self.note(evidence_url=f"https://github.com/{self.repo}/issues/42")
        path = self.write_notes([note])
        before = path.read_bytes()
        current = {
            **self.source,
            "url": self.source["url"].replace("a" * 40, "b" * 40),
            "text": "1: changed supported caller",
        }
        context = memory.owner_deferral_context(self.root, self.repo, [current])
        item = context["items"][0]
        self.assertEqual(item.get("recorded_source_urls"), [note["source_url"]])
        self.assertNotIn(current["url"], item["recorded_source_urls"])
        self.assertEqual(item["reason"], note["reason"])
        self.assertIn("against current source/callers/contracts", context["caution"])
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse(self.path.parent.exists())

    def test_reviewed_blob_already_identifies_source_without_extra_urls(self):
        self.initialize()
        environment = {
            **self.source,
            "url": self.source["url"].replace("src/subject.py", "collect_env.py"),
        }
        reviewed = self.source["url"].replace("a" * 40, "c" * 40)
        evidence = reviewed.replace(
            "raw.githubusercontent.com/" + self.repo + "/",
            "github.com/" + self.repo + "/blob/",
        ) + "#L4-L8"
        self.defer(1, source=environment, evidence_url=evidence)
        item = self.deferrals()["items"][0]
        self.assertEqual(item["source_paths"], ["src/subject.py"])
        self.assertNotIn("recorded_source_urls", item)
        self.assertEqual(item["evidence_url"], evidence)

    def test_delivery_thread_advice_preserves_its_recorded_source(self):
        self.initialize()
        evidence = f"https://github.com/{self.repo}/pull/42"
        self.defer(1, evidence_url=evidence)
        current = {**self.source, "url": self.source["url"].replace("a" * 40, "b" * 40)}
        item = memory.owner_deferral_context(
            self.root, self.repo, [current]
        )["items"][0]
        self.assertEqual(item.get("recorded_source_urls"), [self.source["url"]])
        self.assertEqual(item["evidence_url"], evidence)

    def test_recorded_references_are_public_pinned_bounded_and_optional(self):
        good = self.source["url"]
        other = good.replace("subject.py", "other.py")
        wanted = {"src/subject.py", "src/other.py"}
        for bad in (
            good + "?private=hidden",
            good + "#private-fragment",
            good.replace("a" * 40, "main"),
            good.replace(self.repo, "other/repository"),
            good.replace("src/subject.py", "src/../subject.py"),
            good.replace("src/subject.py", "src/%2e%2e/subject.py"),
            good + "\n",
            good.replace("https://", "http://"),
        ):
            with self.subTest(url=bad):
                self.assertEqual(
                    memory._pinned_source_urls([{"url": bad}], self.repo, wanted), []
                )
        sources = [{"url": url} for url in (
            good, good, other, good.replace("a" * 40, "d" * 40)
        )]
        self.assertEqual(
            memory._pinned_source_urls(sources, self.repo, wanted), [good, other]
        )
        self.assertEqual(memory._pinned_source_urls(None, self.repo, wanted), [])
        blob = good.replace(
            "raw.githubusercontent.com/" + self.repo + "/",
            "github.com/" + self.repo + "/blob/",
        ) + "#L2-L5"
        self.assertEqual(
            memory._pinned_source_urls([{"url": blob}], self.repo, wanted), [good]
        )

    def test_reference_context_keeps_the_primary_evidence_budget(self):
        self.write_notes([self.note(evidence_url=f"https://github.com/{self.repo}/pull/42")])
        context = self.deferrals()
        self.assertEqual(context["items"][0]["recorded_source_urls"], [self.source["url"]])
        primary = {"repo": self.repo, "sources": [dict(self.source)]}
        limit = len(json.dumps(primary, ensure_ascii=False, sort_keys=True).encode()) + 1
        packet = {**primary, "owner_deferrals": context}
        memory.fit_publication_context(packet, limit)
        memory.restore_publication_context(packet, {"owner_deferrals": context}, limit)
        self.assertEqual(packet, primary)

    def test_source_notes_are_optional_bounded_and_require_explicit_fields(self):
        path = self.write_notes([self.note()])
        for text in (
            "{broken",
            "[]",
            "[" * 2000,
            json.dumps({"not": "a list"}),
            " " * (memory.OWNER_NOTE_LIMIT_BYTES + 1),
            json.dumps([self.note(private_log="do not export")]),
        ):
            with self.subTest(text=text[:30]):
                path.write_text(text, encoding="utf-8")
                self.assertIsNone(self.deferrals())
                self.assertEqual(path.read_text(encoding="utf-8"), text)

    def test_source_notes_deduplicate_with_delivery_and_preserve_scan_caps(self):
        self.initialize()
        self.defer(
            1, reason=self.note()["reason"], reopen_when=self.note()["reopen_when"]
        )
        self.write_notes([self.note(), self.note(), self.note(reason="Newest note")])
        result = self.deferrals()
        self.assertEqual(len(result["items"]), 2)
        self.assertEqual(result["items"][0]["reason"], "Newest note")
        self.assertEqual(result["items"][1]["reason"], self.note()["reason"])

    def test_source_notes_foreign_unpinned_private_and_wrong_file_are_ignored(self):
        for changes in (
            {"repo": "other/project"},
            {"source_url": self.source["url"].replace("subject", "other")},
            {"source_url": self.source["url"].replace("a" * 40, "main")},
            {"evidence_url": "https://github.com/other/project/commit/" + "a" * 40},
            {"evidence_url": "https://github.com/public/project/blob/main/subject.py"},
            {"reason": "Read D:/work/private/evidence.json"},
            {"prior_hypothesis": "Read /workspace/private/log"},
            {"reopen_when": None},
            {"reason": "r" * 1001},
        ):
            with self.subTest(changes=changes):
                self.write_notes([self.note(**changes)])
                self.assertIsNone(self.deferrals())

    def test_source_notes_survive_optional_unavailable_delivery_history(self):
        self.initialize()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DROP TABLE delivery")
        before = self.path.read_bytes()
        self.write_notes([self.note()])
        self.assertIsNotNone(self.deferrals())
        self.assertEqual(self.path.read_bytes(), before)

    def test_source_notes_cannot_create_paid_work_or_suppress_changed_source(self):
        config = {
            "objective": "test",
            "queue_target": 8,
            "source_windows": 2,
            "repos": [
                {"repo": self.repo, "question": "test", "source_prefixes": ["src/"]}
            ],
        }
        scout.initialize(self.root)
        config_path = self.root / "config.json"
        config_path.write_text(json.dumps(config), encoding="utf-8")
        producer = research.ResearchProducer(self.root, config_path, context=object())
        spec = producer.config["repos"][0]
        self.assertTrue(producer.emit("before", spec, [self.source], "source_audit"))
        self.write_repository_notes([self.note()])
        self.assertFalse(producer.emit("same", spec, [self.source], "source_audit"))
        newer = {**self.source, "text": "1: new supported caller"}
        self.assertTrue(producer.emit("new", spec, [newer], "source_audit"))
        with scout.connect(self.root) as db:
            rows = db.execute("SELECT packet FROM jobs ORDER BY created,id").fetchall()
        self.assertEqual(len(rows), 2)
        packet = json.loads(rows[-1][0])
        self.assertEqual(packet["sources"], [newer])
        self.assertEqual(
            packet["owner_deferrals"]["items"][0]["reason"], self.note()["reason"]
        )

    def test_deferrals_missing_or_unavailable_history_is_optional(self):
        self.assertIsNone(self.deferrals())
        self.assertFalse(self.path.parent.exists())
        self.initialize()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DROP TABLE delivery")
        before = self.path.read_bytes()
        self.assertIsNone(self.deferrals())
        self.assertEqual(self.path.read_bytes(), before)

    def test_deferrals_same_file_only_capped_deduplicated_without_raw_logs(self):
        self.initialize()
        self.defer(1)
        self.defer(2)  # Same decision is not shown twice.
        other = {"url": self.source["url"].replace("subject.py", "other.py")}
        self.defer(3, source=other, reason="Different file", evidence_url=(
            f"https://github.com/{self.repo}/blob/{'a' * 40}/src/other.py"))
        self.defer(4, reason="r" * 800, reopen_when="w" * 800)
        self.defer(5, reason="third note")
        before = self.path.read_bytes()
        context = self.deferrals()
        self.assertEqual(len(context["items"]), 2)
        self.assertEqual(context["items"][0]["reason"], "third note")
        second = context["items"][1]
        self.assertEqual(len(second["reason"]), 350)
        self.assertEqual(len(second["reopen_when"]), 350)
        self.assertTrue(second["truncated"])
        self.assertEqual(second["source_paths"], ["src/subject.py"])
        self.assertNotIn("private_log", json.dumps(context))
        self.assertIn("not a no-bug", context["caution"])
        self.assertIn("Never reject", context["caution"])
        self.assertEqual(self.path.read_bytes(), before)

    def test_deferrals_invalid_foreign_or_model_review_records_are_ignored(self):
        self.initialize()
        self.defer(
            1, evidence_url="https://github.com/other/project/commit/" + "a" * 40
        )
        self.defer(2, evidence_url="https://github.com/public/project/blob/main/x.py")
        self.defer(3, reason="")
        self.defer(4, reopen_when=None)
        self.defer(5, reason="r" * 1001)
        self.add(6, "", state="OWNER_PARKED", result="{broken")
        self.add(7, "", state="OWNER_PARKED", result='{"owner_disposition":[]}')
        self.add(8, "", state="OWNER_PARKED", payload="[]")
        self.add(
            9,
            "",
            state="REPRODUCED",
            result=json.dumps(
                {
                    "owner_disposition": {
                        "reason": "Model verdict",
                        "reopen_when": "x",
                        "evidence_url": "https://github.com/public/project/commit/"
                        + "a" * 40,
                    }
                }
            ),
        )
        self.assertIsNone(self.deferrals())

    def test_deferrals_scan_only_latest_24_without_claiming_exhaustiveness(self):
        self.initialize()
        self.defer(1)
        other = {"url": self.source["url"].replace("subject.py", "other.py")}
        for id in range(2, 27):
            self.defer(id, source=other, evidence_url=(
                f"https://github.com/{self.repo}/blob/{'a' * 40}/src/other.py"))
        self.assertIsNone(self.deferrals())

    def test_deferral_local_artifact_locations_are_not_exported_or_erased(self):
        self.initialize()
        examples = [
            "Evidence: runs/private-check/result.json",
            "Evidence: D:/work/private/result.json",
            r"Evidence: C:\Users\someone\private.txt",
            "Evidence: /workspace/kernel-opt/closures/private",
            r"Evidence: \\server\share\private.txt",
            "Reopen with ./raw/private.log",
            "x" * 600 + " runs/private-after-display-cap/result.json",
        ]
        for i, reason in enumerate(examples, 1):
            self.defer(i, reason=reason)
        self.defer(20, reopen_when="Read /home/user/private/result.json")
        self.defer(21, reason="Public src/subject.py contract is incomplete")
        before = self.path.read_bytes()
        context = self.deferrals()
        self.assertEqual(len(context["items"]), 1)
        self.assertEqual(
            context["items"][0]["reason"],
            "Public src/subject.py contract is incomplete",
        )
        self.assertEqual(self.path.read_bytes(), before)

    def test_pinned_public_runs_directory_remains_eligible_evidence(self):
        self.initialize()
        public = f"https://github.com/{self.repo}/blob/{'a' * 40}/runs/repro.py"
        self.defer(1, reason="Public reproducer: " + public)
        self.assertEqual(
            self.deferrals()["items"][0]["reason"], "Public reproducer: " + public
        )

    def test_deferral_evidence_can_be_an_exact_removal_commit(self):
        self.initialize()
        url = "https://github.com/public/project/commit/" + "b" * 40
        self.defer(1, evidence_url=url)
        self.assertEqual(self.deferrals()["items"][0]["evidence_url"], url)

    def test_deferral_memory_drops_before_publications_and_primary_sources(self):
        packet = {
            "sources": [self.source],
            "owner_publications": {"items": ["small"]},
            "owner_deferrals": {"items": ["x" * 2000]},
        }
        baseline = json.loads(json.dumps(packet["sources"]))
        memory.fit_publication_context(packet, 500, "prefix")
        self.assertNotIn("owner_deferrals", packet)
        self.assertIn("owner_publications", packet)
        self.assertEqual(packet["sources"], baseline)

    def test_initial_source_packet_retains_advice_in_remaining_1528_bytes(self):
        scout.initialize(self.root)
        config_path = self.root / "config.json"
        config_path.write_text(json.dumps({
            "objective": "test", "queue_target": 8, "source_windows": 2,
            "repos": [{"repo": self.repo, "question": "inspect supported caller",
                       "source_prefixes": ["src/"]}],
        }), encoding="utf-8")
        producer = research.ResearchProducer(self.root, config_path, context=object())
        spec = producer.config["repos"][0]
        self.assertTrue(producer.emit("fit-baseline", spec, [self.source], "source_audit"))
        with scout.connect(self.root) as db:
            baseline = json.loads(db.execute("SELECT packet FROM jobs").fetchone()[0])
        # The retained operational packet had 1,528 bytes left for advice.
        # Keep that allowance fixed, rather than deriving it from the warning.
        padding = scout.MAX_INPUT_BYTES - 1528 - len(
            scout.build_prompt(scout.dumps(baseline)).encode("utf-8")
        )
        self.assertGreater(padding, 0)
        source = {**self.source, "text": self.source["text"] + "x" * padding}
        note = {
            "repo": self.repo, "source_url": self.source["url"],
            "prior_hypothesis": (
                "Workspace maximum-token capacity needs a complete constructor/consumer trace"
            ),
            "reason": "r" * 350, "reopen_when": "s" * 350,
            "evidence_url": f"https://github.com/{self.repo}/blob/{'a' * 40}/src/subject.py",
        }
        note_writer.write_indexed_note(self.root, note)
        self.assertTrue(producer.emit("fit-advice", spec, [source], "source_audit"))
        with scout.connect(self.root) as db:
            packet = json.loads(db.execute(
                "SELECT packet FROM jobs ORDER BY created DESC,id DESC LIMIT 1"
            ).fetchone()[0])
            self.assertEqual(db.execute("SELECT count(*) FROM jobs").fetchone()[0], 2)
        self.assertEqual(packet["sources"], [source])
        self.assertLessEqual(len(scout.build_prompt(scout.dumps(packet)).encode("utf-8")),
                             scout.MAX_INPUT_BYTES)
        self.assertTrue("owner_deferrals" in packet, "bounded advice was dropped")
        self.assertEqual(packet["owner_deferrals"]["items"][0]["reason"], note["reason"])
        self.assertEqual(packet["owner_deferrals"]["items"][0]["reopen_when"],
                         note["reopen_when"])

    def test_new_packets_get_owner_deferrals_without_replaying_seen_source(self):
        self.initialize()
        config = {
            "objective": "test",
            "queue_target": 8,
            "source_windows": 2,
            "repos": [
                {"repo": self.repo, "question": "test", "source_prefixes": ["src/"]}
            ],
        }
        scout.initialize(self.root)
        config_path = self.root / "config.json"
        config_path.write_text(json.dumps(config), encoding="utf-8")
        producer = research.ResearchProducer(self.root, config_path, context=object())
        spec = producer.config["repos"][0]
        self.assertTrue(producer.emit("before", spec, [self.source], "source_audit"))
        self.defer(1)
        self.assertFalse(producer.emit("same", spec, [self.source], "source_audit"))
        newer = {**self.source, "text": "1: new supported caller"}
        self.assertTrue(producer.emit("new", spec, [newer], "source_audit"))
        with scout.connect(self.root) as db:
            packets = [
                json.loads(row[0])
                for row in db.execute("SELECT packet FROM jobs ORDER BY created,id")
            ]
        self.assertEqual(len(packets), 2)
        self.assertNotIn("owner_deferrals", packets[0])
        self.assertIn("owner_deferrals", packets[1])
        self.assertEqual(packets[1]["sources"], [newer])

    def test_direct_enqueue_deferral_changes_do_not_create_a_new_paid_task(self):
        scout.initialize(self.root)
        packet = {
            "name": "fixture",
            "question": "inspect contract",
            "repo": self.repo,
            "sources": [self.source],
        }
        initial = scout.enqueue(self.root, packet)
        for note in ("old deferral", "new reopening condition"):
            changed = {**packet, "owner_deferrals": {"items": [note]}}
            self.assertEqual(scout.enqueue(self.root, changed), initial)
        with scout.connect(self.root) as db:
            rows = db.execute("SELECT packet FROM jobs").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertNotIn("owner_deferrals", json.loads(rows[0][0]))
        changed_source = {**self.source, "text": "new source evidence"}
        self.assertNotEqual(
            scout.enqueue(self.root, {**packet, "sources": [changed_source]}), initial
        )

    def test_missing_or_unavailable_database_is_optional_and_not_created(self):
        self.assertIsNone(self.read())
        self.assertFalse(self.path.parent.exists())
        self.initialize()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DROP TABLE delivery")
        before = self.path.read_bytes()
        self.assertIsNone(self.read())
        self.assertEqual(self.path.read_bytes(), before)

    def test_matching_paths_prioritized_and_urls_deduplicated_without_mutation(self):
        self.initialize()
        self.add(1, "https://github.com/public/project/pull/1")
        for id in range(2, 6):
            other = {"url": self.source["url"].replace("subject.py", "other.py")}
            self.add(id, f"https://github.com/public/project/pull/{id}", source=other)
        self.add(6, "https://github.com/public/project/pull/5", source=other)
        before = self.path.read_bytes()
        context = self.read()
        self.assertEqual(
            [x["url"].rsplit("/", 1)[-1] for x in context["items"]], ["1", "5", "4"]
        )
        self.assertEqual(len(context["items"][0]["prior_hypothesis"]), 200)
        self.assertEqual(context["items"][0]["source_paths"], ["src/subject.py"])
        self.assertIn("Never reject or publish", context["caution"])
        self.assertEqual(self.path.read_bytes(), before)

    def test_merged_publication_keeps_the_matching_path_inside_display_cap(self):
        self.initialize()
        url = f"https://github.com/{self.repo}/pull/1"
        self.add(1, url)
        others = [{"url": self.source["url"].replace("subject.py", name)}
                  for name in ("a.py", "b.py")]
        self.add(2, url, payload=json.dumps({"packet": {"sources": others}}))
        before = self.path.read_bytes()
        context = self.read()
        self.assertEqual(len(context["items"]), 1)
        self.assertEqual(context["items"][0]["source_paths"],
                         ["src/subject.py", "src/a.py"])
        self.assertEqual(self.path.read_bytes(), before)

    def test_invalid_cross_repo_and_nonterminal_records_do_not_enter_context(self):
        self.initialize()
        self.add(1, "https://github.com/other/project/pull/1")
        self.add(2, "https://github.com/public/project/pull/2", repo="other/project")
        self.add(3, "https://github.com/public/project/pull/3", state="TESTING")
        self.add(4, "https://github.com/public/project/pull/4", result="{broken")
        self.add(5, "https://github.com/public/project/pull/5", payload="[]")
        self.add(6, "https://github.com/public/project/pull/6", result="x" * 200000)
        self.add(7, "https://github.com/public/project/pull/7/files")
        self.assertIsNone(self.read())
        self.assertEqual(
            memory.source_paths([{"url": "https://[malformed"}], self.repo), set()
        )

    def test_row_scan_is_bounded_and_never_claims_exhaustiveness(self):
        self.initialize()
        for id in range(1, 31):
            other = {"url": self.source["url"].replace("subject.py", "other.py")}
            self.add(
                id,
                f"https://github.com/public/project/pull/{id}",
                source=self.source if id == 1 else other,
            )
        context = self.read()
        self.assertEqual(
            [x["url"].rsplit("/", 1)[-1] for x in context["items"]], ["30", "29", "28"]
        )
        self.assertIn("not an exhaustive", context["caution"])

    def test_optional_memory_drops_before_primary_source_clipping(self):
        packet = {
            "sources": [self.source],
            "owner_publications": {"items": ["x" * 2000]},
        }
        baseline = json.loads(json.dumps(packet["sources"]))
        memory.fit_publication_context(packet, 500, "prefix")
        self.assertNotIn("owner_publications", packet)
        self.assertEqual(packet["sources"], baseline)

    def test_producer_reads_fresh_memory_but_does_not_replay_identical_evidence(self):
        self.initialize()
        config = {
            "objective": "test",
            "queue_target": 8,
            "source_windows": 2,
            "repos": [
                {"repo": self.repo, "question": "test", "source_prefixes": ["src/"]}
            ],
        }
        scout.initialize(self.root)
        config_path = self.root / "config.json"
        config_path.write_text(json.dumps(config), encoding="utf-8")
        producer = research.ResearchProducer(self.root, config_path, context=object())
        spec = producer.config["repos"][0]
        self.assertTrue(producer.emit("before", spec, [self.source], "source_audit"))
        self.add(1, "https://github.com/public/project/pull/1")
        self.assertFalse(
            producer.emit("same-source-new-memory", spec, [self.source], "source_audit")
        )
        newer = {**self.source, "text": "1: changed primary source"}
        self.assertTrue(producer.emit("new-source", spec, [newer], "source_audit"))
        with scout.connect(self.root) as db:
            packets = [
                json.loads(row[0])
                for row in db.execute("SELECT packet FROM jobs ORDER BY created,id")
            ]
        self.assertEqual(len(packets), 2)
        self.assertNotIn("owner_publications", packets[0])
        self.assertEqual(
            packets[1]["owner_publications"]["items"][0]["url"],
            "https://github.com/public/project/pull/1",
        )
        self.assertEqual(packets[1]["sources"], [newer])


class SourceOnlyPublicationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.repo = "public/project"
        self.source = {
            "url": f"https://raw.githubusercontent.com/{self.repo}/{'a' * 40}/src/subject.py"
        }
        self.note = {
            "repo": self.repo,
            "prior_hypothesis": "Finite update after genuine overflow",
            "source_url": self.source["url"],
            "pr_url": "https://github.com/public/project/pull/123",
        }
        self.path = self.root / "owner-publication-notes.json"

    def write(self, notes):
        self.path.write_text(json.dumps(notes), encoding="utf-8")

    def read(self):
        return memory.publication_context(self.root, self.repo, [self.source])

    def test_source_only_link_without_queue_creates_no_delivery_or_test_verdict(self):
        self.write([self.note])
        before = self.path.read_bytes()
        context = self.read()
        self.assertEqual(context["items"][0]["url"], self.note["pr_url"])
        self.assertEqual(context["items"][0]["source_paths"], ["src/subject.py"])
        self.assertIn("not an exhaustive", context["caution"])
        self.assertEqual(
            set(context["items"][0]), {"url", "prior_hypothesis", "source_paths"}
        )
        self.assertFalse((self.root / "delivery").exists())
        self.assertEqual(self.path.read_bytes(), before)

    def test_source_only_matching_paths_precede_unrelated_paths_with_same_cap(self):
        notes = [{**self.note, "source_url": self.source["url"].replace("subject.py", name)}
                 for name in ("a.py", "b.py", "subject.py", "z.py")]
        self.write(notes)
        before = self.path.read_bytes()
        context = self.read()
        self.assertEqual(context["items"][0]["source_paths"],
                         ["src/subject.py", "src/a.py"])
        context = memory.publication_context(self.root, self.repo, [
            {"url": self.source["url"].replace("subject.py", name)}
            for name in ("subject.py", "z.py")])
        self.assertEqual(context["items"][0]["source_paths"],
                         ["src/subject.py", "src/z.py"])
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse((self.root / "delivery").exists())

    def test_source_only_no_matching_path_keeps_stable_lexical_fallback(self):
        self.write([{**self.note, "source_url": self.source["url"].replace("subject.py", name)}
                    for name in ("c.py", "a.py", "b.py")])
        self.assertEqual(self.read()["items"][0]["source_paths"],
                         ["src/a.py", "src/b.py"])

    def test_independent_note_survives_corrupt_queue(self):
        self.write([self.note])
        directory = self.root / "delivery"
        directory.mkdir()
        db = directory / "delivery.sqlite"
        db.write_bytes(b"not a database")
        self.assertIsNotNone(self.read())
        self.assertEqual(db.read_bytes(), b"not a database")

    def test_invalid_or_extra_fields_and_private_titles_are_not_exposed(self):
        for change in (
            {"repo": "other/project"},
            {"pr_url": "https://github.com/other/project/pull/123"},
            {"pr_url": "https://github.com/public/project/issues/123"},
            {"pr_url": "https://github.com/public/project/pull/123#discussion"},
            {
                "source_url": "https://raw.githubusercontent.com/public/project/main/src/subject.py"
            },
            {
                "source_url": "https://raw.githubusercontent.com/other/project/"
                + "a" * 40
                + "/src/subject.py"
            },
            {"source_url": None},
            {"prior_hypothesis": "D:/private/run"},
            {"prior_hypothesis": "x" * 201},
            {"prior_hypothesis": None},
            {"correctness": "PASS"},
        ):
            with self.subTest(change=change):
                self.write([{**self.note, **change}])
                self.assertIsNone(self.read())

    def test_malformed_and_oversized_notes_are_optional(self):
        for value in ("null", "{}", "invalid", "[" * 2000, " " * 65537):
            self.path.write_text(value, encoding="utf-8")
            self.assertIsNone(self.read())

    def test_large_mixed_repository_list_keeps_valid_requested_repository(self):
        foreign = {**self.note, "repo": "other/project"}
        self.write([self.note, *([foreign] * 41)])
        before = self.path.read_bytes()
        self.assertEqual(self.read()["items"][0]["url"], self.note["pr_url"])
        self.assertEqual(self.path.read_bytes(), before)

    def test_valid_distinct_row_cap_not_duplicate_or_invalid_row_count(self):
        notes = [
            {**self.note, "pr_url": f"https://github.com/{self.repo}/pull/{i}"}
            for i in range(1, 27)
        ]
        self.write([*notes, *([notes[-1]] * 25), *([None] * 25)])
        rows = memory.owner_publication_rows(self.root, self.repo)
        self.assertEqual(len(rows), 24)
        urls = [json.loads(row[1])["pr"]["url"] for row in rows]
        self.assertEqual(urls[0], notes[-1]["pr_url"])
        self.assertEqual(urls[-1], notes[2]["pr_url"])

    def test_repository_file_survives_oversized_legacy_and_takes_precedence(self):
        path = memory.owner_publication_note_path(self.root, self.repo)
        self.assertEqual(path.name, "public%2Fproject.json")
        self.assertIsNone(memory.owner_publication_note_path(self.root, "../escape"))
        path.parent.mkdir()
        newest = {**self.note, "prior_hypothesis": "Newer reviewed coverage"}
        path.write_text(json.dumps([newest]), encoding="utf-8")
        self.path.write_text(" " * 65537, encoding="utf-8")
        self.assertEqual(
            self.read()["items"][0]["prior_hypothesis"], newest["prior_hypothesis"]
        )
        self.write([self.note])
        self.assertEqual(len(self.read()["items"]), 1)
        self.assertEqual(
            self.read()["items"][0]["prior_hypothesis"], newest["prior_hypothesis"]
        )
        path.write_text("invalid", encoding="utf-8")
        self.assertEqual(
            self.read()["items"][0]["prior_hypothesis"], self.note["prior_hypothesis"]
        )

    def test_repository_file_keeps_validation_and_independent_byte_bound(self):
        path = memory.owner_publication_note_path(self.root, self.repo)
        path.parent.mkdir()
        self.write([self.note])
        for value in (
            " " * (memory.OWNER_NOTE_LIMIT_BYTES + 1),
            json.dumps([{**self.note, "correctness": "PASS"}]),
            json.dumps([{**self.note, "prior_hypothesis": "D:/private/run"}]),
            json.dumps(
                [{**self.note, "pr_url": "https://github.com/other/project/pull/1"}]
            ),
        ):
            with self.subTest(value=value[:60]):
                path.write_text(value, encoding="utf-8")
                self.assertEqual(
                    len(memory.owner_publication_rows(self.root, self.repo)), 1
                )
                self.assertEqual(self.read()["items"][0]["url"], self.note["pr_url"])
                self.assertEqual(path.read_text(encoding="utf-8"), value)

    def test_note_and_queue_duplicates_do_not_consume_extra_hint_slots(self):
        self.write([self.note, self.note])
        directory = self.root / "delivery"
        directory.mkdir()
        with closing(sqlite3.connect(directory / "delivery.sqlite")) as db, db:
            db.execute(
                "CREATE TABLE delivery(id,repo,title,state,updated_at,result,payload)"
            )
            db.execute(
                "INSERT INTO delivery VALUES(?,?,?,?,?,?,?)",
                (
                    1,
                    self.repo,
                    "old summary",
                    "PR_OPEN",
                    0,
                    json.dumps({"pr": {"url": self.note["pr_url"]}}),
                    json.dumps({"packet": {"sources": [self.source]}}),
                ),
            )
        self.assertEqual(len(self.read()["items"]), 1)

    def test_same_file_first_with_three_hint_cap(self):
        notes = [
            {
                **self.note,
                "pr_url": f"https://github.com/public/project/pull/{i}",
                "source_url": self.source["url"].replace("subject.py", f"other{i}.py"),
            }
            for i in range(1, 7)
        ]
        self.write([self.note, *notes])
        items = self.read()["items"]
        self.assertEqual(len(items), 3)
        self.assertEqual(items[0]["url"], self.note["pr_url"])


if __name__ == "__main__":
    unittest.main()
