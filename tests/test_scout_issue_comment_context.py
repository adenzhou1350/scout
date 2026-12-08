"""A requested public comment window replaces additional blind lookups."""

import hashlib
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import kimi_scout as scout  # noqa: E402
import kimi_scout_research as research  # noqa: E402
from scout_cited_issue import (  # noqa: E402
    CommentAnchorUnavailable, related_issue_comment, requested_issue_comment,
)
from tests.test_kimi_scout_research import Context  # noqa: E402

ISSUE = "https://github.com/a/b/issues/42"
URL = ISSUE + "#issuecomment-123"
API = "https://api.github.com/repos/a/b"
SOURCES = [{"url": ISSUE, "text": "Report"}, {"url": URL, "text": "Clipped reply"}]


def response(body):
    return dict(id=123, html_url=URL, issue_url=API + "/issues/42", body=body)


class RequestTests(unittest.TestCase):
    def test_only_one_displayed_same_repo_comment_and_parent_are_eligible(self):
        for request, expected in (
            ('Read comment(123)', (42, 123, "")),
            ('Read comment(123, "provider")', (42, 123, "provider")),
            ('Read comment(123, "\\\"provider\\\"")', (42, 123, '"provider"')),
            ('comment(124)', None), ('comment(0)', None),
            ('comment(123, " ")', None), ('comment(123, "' + "x" * 121 + '")', None),
            ('comment(123, "\\q")', None),
            ('comment(123, "\\ud800")', None),
            ('comment(123) comment(123)', None),
            ('x' * 2000 + 'comment(123)', None),
        ):
            with self.subTest(request=request):
                self.assertEqual(requested_issue_comment(
                    "a/b", SOURCES, {"next_check": request}), expected)
        for sources in (SOURCES[:1], SOURCES[1:],
                        [SOURCES[0], {"url": URL + "?token=x"}],
                        [SOURCES[0], {"url": URL.replace("a/b", "other/repo")}],
                        [SOURCES[0], {"url": URL.replace("issues", "pull")}],
                        [None]):
            with self.subTest(sources=sources):
                self.assertIsNone(requested_issue_comment(
                    "a/b", sources, {"next_check": "comment(123)"}))

    def test_configuration_is_opt_in_and_boolean(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "config.json"
            for value in (True, False, 1, "true", None):
                spec = dict(repo="a/b", source_prefixes=["src/"], question="Check",
                            followup_issue_comment_context=value)
                path.write_text(json.dumps(dict(objective="Evidence", queue_target=4, repos=[spec])))
                if type(value) is bool:
                    research.configuration(path)
                else:
                    with self.assertRaisesRegex(ValueError, "followup_issue_comment_context"):
                        research.configuration(path)


class PromptGuideTests(unittest.TestCase):
    def test_module_alias_guide_requires_python_primary_and_import_reader(self):
        for python_primary, imports in ((True, True), (True, False), (False, True)):
            with self.subTest(python_primary=python_primary, imports=imports), tempfile.TemporaryDirectory() as d:
                root = Path(d)
                scout.initialize(root)
                spec = {"repo": "a/b", "source_prefixes": ["src/"], "question": "Check",
                        "followup_import_context": imports, "followup_code_search": True}
                config = root / "config.json"
                config.write_text(json.dumps({"objective": "Evidence", "queue_target": 4, "repos": [spec]}))
                sources = [{"url": "https://raw.githubusercontent.com/a/b/" + "a" * 40 + "/src/read.py",
                            "text": "1: import a.b as module"}] if python_primary else SOURCES
                with patch.object(research, "lesson_suggestions", return_value={"status": "NO_MATCH"}):
                    producer = research.ResearchProducer(root, config, context=Context())
                    producer.lessons = []
                    self.assertTrue(producer.emit("module-guide", spec, sources, "source_audit"))
                with scout.connect(root) as db:
                    packet = json.loads(db.execute("SELECT packet FROM jobs").fetchone()[0])
                self.assertEqual("definition(alias.Class.method)" in packet["question"], python_primary and imports)
                self.assertEqual(packet["sources"], sources)
                self.assertEqual(producer.context.calls, [])

    def test_comment_guide_requires_a_request_admitted_by_the_existing_reader(self):
        cases = [
            (SOURCES, True, True),
            (SOURCES[:1], True, False),
            (SOURCES[1:], True, False),
            ([SOURCES[0], {"url": URL.replace("a/b", "other/repo"), "text": "Reply"}], True, False),
            (SOURCES, False, False),
        ]
        for sources, enabled, expected in cases:
            with self.subTest(sources=sources, enabled=enabled), tempfile.TemporaryDirectory() as d:
                root = Path(d)
                scout.initialize(root)
                spec = {"repo": "a/b", "source_prefixes": ["src/"], "question": "Check",
                        "followup_issue_comment_context": enabled, "followup_code_search": True}
                config = root / "config.json"
                config.write_text(json.dumps({"objective": "Evidence", "queue_target": 4, "repos": [spec]}))
                with patch.object(research, "lesson_suggestions", return_value={"status": "NO_MATCH"}):
                    producer = research.ResearchProducer(root, config, context=Context())
                    producer.lessons = []
                    self.assertTrue(producer.emit("guide", spec, sources, "source_audit"))
                with scout.connect(root) as db:
                    packet = json.loads(db.execute("SELECT packet FROM jobs").fetchone()[0])
                self.assertEqual("comment(ID" in packet["question"], expected)
                self.assertEqual(packet["sources"], sources)
                self.assertIn("repository_references(NAME, DIRECTORY)", packet["question"])
                self.assertNotIn("vllm/model_executor", packet["question"])
                self.assertEqual(producer.context.calls, [])


class ReadTests(unittest.TestCase):
    def setUp(self):
        self.context = Mock()
        self.context._public.return_value = "a/b"

    def test_unique_middle_anchor_keeps_literal_json_line_and_bounded_read(self):
        body = "HEAD" + "x" * 12000 + '{"provider":"unverified-public-provider"}' + "y" * 9000
        self.context._json.return_value = response(body)
        self.context._json.return_value['user'] = {'login': 'another-contributor'}
        source = related_issue_comment(self.context, "a/b", 42, 123, '"provider"')
        self.context._json.assert_called_once_with(API + "/issues/comments/123", limit=300_000)
        self.assertIn('{"provider":"unverified-public-provider"}', source["text"])
        self.assertLessEqual(len(source["text"]), 5000)
        meta = source["issue_comment_expansion"]
        self.assertEqual(meta["body_sha256"], hashlib.sha256(body.encode()).hexdigest())
        self.assertIn(body[meta["retrieved_start"]:meta["retrieved_end"]], source["text"])
        self.assertTrue(source["truncated"])
        self.assertEqual(source.get('observed_author_login'), 'another-contributor')
        self.assertTrue(source["exact_hint_matched"])
        self.assertNotIn("qualified", source)

    def test_beginning_is_literal_and_short_comment_is_complete(self):
        for body in ("short reply", "\u200c" * 9000):
            self.context._json.return_value = response(body)
            source = related_issue_comment(self.context, "a/b", 42, 123, "")
            self.assertTrue(source["text"].startswith(body[:4800]))
            self.assertEqual(source["truncated"], len(body) > 4800)

    def test_missing_ambiguous_or_changed_identity_never_falls_back_to_other_text(self):
        for mutation, anchor in (
            ({}, "absent"), ({"body": "same same"}, "same"),
            ({"body": "aaaaa"}, "aaaa"),
            ({"id": True}, ""), ({"id": 124}, ""),
            ({"html_url": URL.replace("a/b", "other/repo")}, ""),
            ({"issue_url": API + "/issues/43"}, ""), ({"body": None}, ""),
        ):
            with self.subTest(mutation=mutation, anchor=anchor):
                self.context._json.return_value = response("body") | mutation
                with self.assertRaises(ValueError):
                    related_issue_comment(self.context, "a/b", 42, 123, anchor)
        self.context._public.side_effect = ValueError("not public")
        self.context._json.reset_mock()
        with self.assertRaises(ValueError):
            related_issue_comment(self.context, "a/b", 42, 123, "")
        self.context._json.assert_not_called()


class FollowupTests(unittest.TestCase):
    def exercise(self, root, enabled=True, error=None, focused=False,
                 request='Read comment(123, "provider")', body=None):
        scout.initialize(root)
        spec = dict(repo="a/b", source_prefixes=["src/"], question="Check",
                    followup_issue_comment_context=enabled,
                    followup_pr_revision_context=True, followup_issue_body_context=True,
                    followup_discussion_context=True)
        config = root / "config.json"
        config.write_text(json.dumps(dict(objective="Evidence", queue_target=4, repos=[spec])))
        context = Context()
        producer = research.ResearchProducer(root, config, context=context)
        primary = context.source("a/b", "a" * 40, "src/kernel.py")
        self.assertTrue(producer.emit(
            "source-root", spec, [SOURCES[0], primary, SOURCES[1]] if focused else [primary, *SOURCES],
            "issue_triage" if focused else "source_audit", focus_issue=42 if focused else None))
        with scout.connect(root) as db:
            row = db.execute("SELECT id,packet FROM jobs").fetchone()
            parent_id = row["id"]
            self.assertEqual('comment(ID' in json.loads(row["packet"])["question"], enabled)
            db.execute("UPDATE jobs SET state='NEEDS_CONTEXT',result=?,finished=? WHERE id=?", (
                json.dumps({"analysis": {"title": "reported bytes", "next_check":
                                         request}}), time.time(), parent_id))
        body = body if body is not None else "x" * 12000 + 'provider=unverified' + "y" * 8000
        progress = {}
        with (patch.object(context, "_public", create=True, return_value="a/b"),
              patch.object(context, "_json", create=True, return_value=response(body),
                           side_effect=error) as fetch,
              patch.object(context, "source", wraps=context.source) as code,
              patch.object(context, "duplicate_sources", wraps=context.duplicate_sources) as duplicate,
              patch.object(context, "issue_linked_pr_context", wraps=context.issue_linked_pr_context) as timeline,
              patch.object(research, "discussion_sources", return_value=[]) as discussions,
              patch.object(research, "pr_revision_sources", return_value=[]) as revisions):
            created = producer.followup(spec, progress)
        return locals()

    def test_complete_visible_comment_does_not_queue_another_review(self):
        with tempfile.TemporaryDirectory() as d:
            v = self.exercise(Path(d), request='comment(123)', body='Clipped reply')
            self.assertFalse(v['created'])
            v['fetch'].assert_called_once()
            with scout.connect(v['root']) as db:
                self.assertEqual(db.execute('SELECT count(*) FROM jobs').fetchone()[0], 1)
            self.assertFalse(v['producer'].followup(v['spec'], {}))

    def test_repeated_comment_requires_new_comment_or_report_text(self):
        for change in ('none', 'comment', 'report'):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as d:
                v = self.exercise(Path(d), request='comment(123)',
                                  body='provider=unverified', focused=change == 'report')
                self.assertTrue(v['created'])
                with scout.connect(v['root']) as db:
                    child = db.execute("SELECT id FROM jobs WHERE state='PENDING'").fetchone()
                    db.execute("UPDATE jobs SET state='NEEDS_CONTEXT',result=?,finished=? WHERE id=?", (
                        json.dumps({'analysis': {'title': 'same comment', 'next_check':
                                                 'comment(123, "provider")'}}),
                        time.time(), child['id']))
                body = v['body'] + (' new observation' if change == 'comment' else '')
                with (patch.object(v['context'], '_public', create=True, return_value='a/b'),
                      patch.object(v['context'], '_json', create=True,
                                   return_value=response(body)) as fetch,
                      patch.object(v['context'], 'issue_sources', return_value=[{
                          'url': ISSUE, 'text': 'Changed report with a new observation'}])):
                    self.assertEqual(v['producer'].followup(v['spec'], {}), change != 'none')
                    fetch.assert_called_once()
                with scout.connect(v['root']) as db:
                    self.assertEqual(db.execute('SELECT count(*) FROM jobs').fetchone()[0],
                                     2 if change == 'none' else 3)

    def test_actual_queue_route_preserves_focus_depth_cap_and_dedup_without_other_lookups(self):
        with tempfile.TemporaryDirectory() as d, patch.object(
                research, "lesson_suggestions", return_value={"status": "NO_MATCH"}):
            v = self.exercise(Path(d))
            self.assertTrue(v["created"])
            v["fetch"].assert_called_once_with(API + "/issues/comments/123", limit=300_000)
            for name in ("code", "duplicate", "timeline", "discussions", "revisions"):
                v[name].assert_not_called()
            with scout.connect(v["root"]) as db:
                child = json.loads(db.execute(
                    "SELECT packet FROM jobs WHERE state='PENDING'").fetchone()[0])
            self.assertEqual(child["sources"][0], v["primary"])
            self.assertNotIn("focus_issue", child)
            self.assertEqual(child["research"]["root_job_id"], v["parent_id"])
            self.assertEqual(child["research"]["parent_job_id"], v["parent_id"])
            self.assertEqual(child["research"]["depth"], 1)
            self.assertIn("provider=unverified", child["sources"][-1]["text"])
            self.assertLessEqual(len((scout.SYSTEM + scout.dumps(child)).encode()), scout.MAX_INPUT_BYTES)
            self.assertFalse(v["producer"].followup(v["spec"], {}))

    def test_disabled_default_does_not_fetch_a_comment_or_advertise_capability(self):
        with tempfile.TemporaryDirectory() as d:
            v = self.exercise(Path(d), enabled=False)
            v["fetch"].assert_not_called()

    def test_undisplayed_comment_does_not_buy_an_unrequested_code_followup(self):
        for request in ('comment(124)', 'Read comment(42, "sticky") or ask the reporter'):
            with self.subTest(request=request), tempfile.TemporaryDirectory() as d:
                v = self.exercise(Path(d), request=request)
                self.assertFalse(v['created'])
                self.assertEqual(v['progress']['undisplayed_comment_requests'], 1)
                for name in ('fetch', 'code', 'duplicate', 'timeline', 'discussions', 'revisions'):
                    v[name].assert_not_called()
                with scout.connect(v['root']) as db:
                    self.assertEqual(db.execute('SELECT count(*) FROM jobs').fetchone()[0], 1)
                self.assertFalse(v['producer'].followup(v['spec'], {}))

    def test_undisplayed_request_can_be_corrected_without_replaying_the_parent(self):
        with tempfile.TemporaryDirectory() as d:
            v = self.exercise(Path(d), request='comment(124)')
            self.assertFalse(v['created'])
            with scout.connect(v['root']) as db:
                db.execute("UPDATE jobs SET result=? WHERE id=?", (
                    json.dumps({'analysis': {'title': 'corrected identity',
                                             'next_check': 'comment(123)'}}), v['parent_id']))
            with (patch.object(v['context'], '_public', create=True, return_value='a/b'),
                  patch.object(v['context'], '_json', create=True,
                               return_value=response('Available reply')) as fetch):
                self.assertTrue(v['producer'].followup(v['spec'], {}))
            fetch.assert_called_once_with(API + '/issues/comments/123', limit=300_000)
            with scout.connect(v['root']) as db:
                self.assertEqual(db.execute('SELECT count(*) FROM jobs').fetchone()[0], 2)

    def test_undisplayed_comment_guard_is_not_enabled_by_default(self):
        with tempfile.TemporaryDirectory() as d:
            v = self.exercise(Path(d), enabled=False, request='comment(124)')
            self.assertTrue(v['created'])
            v['fetch'].assert_not_called()
            self.assertNotIn('undisplayed_comment_requests', v['progress'])

    def test_explicit_source_alternative_is_not_blocked_by_missing_comment(self):
        with tempfile.TemporaryDirectory() as d:
            v = self.exercise(Path(d), request='comment(124) or references(kernel)')
            self.assertTrue(v['created'])
            v['fetch'].assert_not_called()
            v['code'].assert_called()
            self.assertNotIn('undisplayed_comment_requests', v['progress'])

    def test_focused_issue_keeps_normal_refresh_and_existing_owner_wait(self):
        with tempfile.TemporaryDirectory() as d:
            v = self.exercise(Path(d), focused=True)
            self.assertTrue(v["created"])
            v["code"].assert_not_called()
            with scout.connect(v["root"]) as db:
                child = json.loads(db.execute(
                    "SELECT packet FROM jobs WHERE state='PENDING'").fetchone()[0])
            self.assertEqual(child["focus_issue"], 42)
            self.assertEqual(child["sources"][0]["url"], ISSUE)
            self.assertEqual(child["sources"][0]["text"], "Full public report kernel.py index")
            self.assertIn("provider=unverified", child["sources"][-1]["text"])
        with tempfile.TemporaryDirectory() as d, patch.object(
                research, "owner_issue_wait", return_value=True):
            v = self.exercise(Path(d), focused=True)
            self.assertFalse(v["created"])
            v["fetch"].assert_not_called()
            self.assertEqual(v["progress"]["owner_waits_observed"], 1)

    def test_explicit_read_failure_is_visible_without_a_paid_unchanged_child(self):
        for error in (OSError("untrusted transport details"), ValueError("untrusted response"),
                      CommentAnchorUnavailable("no unique anchor")):
            with self.subTest(error=type(error).__name__), tempfile.TemporaryDirectory() as d:
                v = self.exercise(Path(d), error=error)
                self.assertFalse(v["created"])
                self.assertEqual(v["progress"]["issue_comment_context_error"], type(error).__name__)
                with scout.connect(v["root"]) as db:
                    self.assertEqual(db.execute("SELECT count(*) FROM jobs").fetchone()[0], 1)
                for name in ("code", "duplicate", "timeline", "discussions", "revisions"):
                    v[name].assert_not_called()
                with (patch.object(v["context"], "_public", create=True, return_value="a/b"),
                      patch.object(v["context"], "_json", create=True, side_effect=error) as fetch):
                    self.assertFalse(v["producer"].followup(v["spec"], {}))
                if isinstance(error, CommentAnchorUnavailable):
                    fetch.assert_not_called()  # Same failed request must not consume the next poll.
                    with scout.connect(v["root"]) as db:
                        db.execute("UPDATE jobs SET result=? WHERE id=?", (
                            json.dumps({"analysis": {"title": "changed request", "next_check":
                                                     'comment(123, "new literal")'}}), v["parent_id"]))
                    with (patch.object(v["context"], "_public", create=True, return_value="a/b"),
                          patch.object(v["context"], "_json", create=True,
                                       return_value=response("new literal")) as changed):
                        self.assertTrue(v["producer"].followup(v["spec"], {}))
                    changed.assert_called_once()
                else:
                    fetch.assert_called_once()  # A transport error is not a terminal observation.


if __name__ == "__main__":
    unittest.main()
