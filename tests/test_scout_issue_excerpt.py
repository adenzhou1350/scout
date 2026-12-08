"""Literal issue ends survive both ingestion paths and emitted-packet budgets."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import kimi_scout as scout
import kimi_scout_context as context
import kimi_scout_research as research
from scout_issue_excerpt import OMISSION, issue_evidence, issue_text_excerpt, observed_author
from tests.test_kimi_scout_research import Context

REPO = "owner/project"
API = f"https://api.github.com/repos/{REPO}"
OWNER_TEXT = "I can submit a PR with the fix and regression tests."


class IssueExcerptTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.body = "Failure reproduction\n" + "x" * 7000 + "\n" + OWNER_TEXT

    def producer(self, root, ctx=None):
        scout.initialize(root)
        config = root / "config.json"
        config.write_text(json.dumps({"objective": "Offline context check", "queue_target": 4,
                          "repos": [{"repo": REPO, "source_prefixes": ["src/"], "question": "Check boundary"}]}), encoding="utf-8")
        producer = research.ResearchProducer(root, config, context=ctx or Context())
        producer.lessons = []
        return producer

    def work_body(self):
        return ("Environment and observed failure\n" + "startup diagnostics\n" * 350
                + "## Minimal workaround tested locally\n```diff\n"
                + "- assert boundary <= maximum\n+ if boundary > maximum: continue\n```\n"
                + "## Additional logs\n" + "shutdown diagnostics\n" * 300 + OWNER_TEXT)

    def test_middle_workaround_is_literal_and_keeps_head_tail_and_budget(self):
        result = issue_evidence("https://github.com/owner/project/issues/1", "Report", self.work_body())
        self.assertTrue(result["text"].startswith("Report\nEnvironment"))
        self.assertTrue(result["text"].endswith(OWNER_TEXT))
        self.assertIn("## Minimal workaround tested locally", result["text"])
        self.assertIn("+ if boundary > maximum: continue", result["text"])
        self.assertEqual(len(result["text"]), 5000)
        self.assertTrue(result["truncated"])
        self.assertEqual(set(result), {"url", "text", "truncated", "issue_excerpt"})

    def test_bold_cause_keeps_literal_declaration_after_environment(self):
        body = (
            "### Your current environment\n" + "environment diagnostics\n" * 600
            + "### Describe the bug\nMemory doubles after conversion.\n"
            + "Detailed observed memory accounting.\n" * 100
            + "**Cause** (read in the shipped sources):\n"
            + "`PackedLinear.create_weights` installs a placeholder.\n"
            + "Replacing parameters retains the checkpoint storage.\n"
            + "**Reproduction:**\n" + "model arguments\n" * 250 + OWNER_TEXT
        )
        first = issue_text_excerpt(body, 5000)
        second = issue_text_excerpt(first, 5000)
        for text in (first, second):
            self.assertIn("`PackedLinear.create_weights` installs a placeholder.", text)
            self.assertIn("Replacing parameters retains the checkpoint storage.", text)
            self.assertTrue(text.startswith("### Your current environment"))
            self.assertTrue(text.endswith(OWNER_TEXT))
            self.assertLessEqual(len(text), 5000)

    def test_changed_section_keeps_literal_qualifications_within_budget(self):
        quote = "We have a patch, but it is unreviewed; we can submit a PR if wanted."
        for heading in ("## What we changed", "**What we changed** (both changes):"):
            with self.subTest(heading=heading):
                body = ("Environment\n" + "startup diagnostic\n" * 400
                        + heading + "\n" + quote + "\n```diff\n-old\n+new\n```\n"
                        + "## Remaining limitations\n" + "shutdown diagnostic\n" * 400)
                source = issue_evidence("https://github.com/owner/project/issues/1", "Report", body)
                for text in (source["text"], issue_text_excerpt(source["text"], 4000)):
                    self.assertTrue(heading in text, "literal implementation heading missing")
                    self.assertTrue(quote in text, "literal implementation qualification missing")
                    self.assertIn("+new", text)
                    self.assertIn(OMISSION, text)
                    self.assertLessEqual(len(text), 5000)
                self.assertEqual(set(source), {"url", "text", "truncated", "issue_excerpt"})
                self.assertTrue(source["truncated"])

    def test_changed_heading_inside_prose_or_code_is_not_a_section(self):
        for text in ("This **What we changed** is prose.",
                     "```text\n## What we changed\nexample only\n```",
                     "~~~text\n**What we changed**\nexample only\n~~~"):
            body = "environment\n" * 600 + text + "\n" + "tail detail\n" * 600
            available = 5000 - len(OMISSION)
            expected = body[:available - available // 3] + OMISSION + body[-(available // 3):]
            with self.subTest(text=text):
                self.assertEqual(issue_text_excerpt(body, 5000), expected)

    def test_changed_section_survives_actual_packet_repacking(self):
        quote = "We already implemented this; no maintainer approval or validation is claimed."
        body = ("Environment\n" + "startup diagnostic\n" * 400
                + "**What we changed** (we can submit a PR):\n" + quote
                + "\n```diff\n-old\n+new\n```\n## Limitations\n"
                + "shutdown diagnostic\n" * 400)
        source = issue_evidence(f"https://github.com/{REPO}/issues/1", "Report", body)
        first = self.producer(self.root / "first-changed")
        with patch.object(research, "lesson_suggestions", return_value={"status": "NO_MATCH"}):
            self.assertTrue(first.emit("first", first.config["repos"][0], [source], "issue_triage"))
        with scout.connect(first.root) as db:
            packet = json.loads(db.execute("SELECT packet FROM jobs").fetchone()[0])
        self.assertTrue(quote in packet["sources"][0]["text"], "offer omitted from initial packet")
        budget = len((scout.SYSTEM + scout.dumps(packet)).encode("utf-8")) - 600
        second = self.producer(self.root / "second-changed")
        with patch.object(scout, "MAX_INPUT_BYTES", budget), patch.object(
                research, "lesson_suggestions", return_value={"status": "NO_MATCH"}):
            self.assertTrue(second.emit("second", second.config["repos"][0], [source], "issue_triage"))
        with scout.connect(second.root) as db:
            actual = json.loads(db.execute("SELECT packet FROM jobs").fetchone()[0])
        self.assertTrue(quote in actual["sources"][0]["text"], "offer omitted during packet repacking")
        self.assertTrue(actual["sources"][0]["truncated"])
        self.assertLessEqual(len((scout.SYSTEM + scout.dumps(actual)).encode("utf-8")), budget)

    def test_bold_cause_in_prose_or_fences_does_not_change_excerpt(self):
        for heading in (
            "Do not promote **Cause** into a section:",
            "**Cause** is a conjecture in prose.",
            "```text\n**Cause**\nFake diagnostic\n```",
            "~~~text\n**Cause**\nFake diagnostic\n~~~",
        ):
            body = "environment\n" * 600 + heading + "\n" + "tail detail\n" * 600
            available = 5000 - len(OMISSION)
            expected = body[:available - available // 3] + OMISSION + body[-(available // 3):]
            with self.subTest(heading=heading):
                self.assertEqual(issue_text_excerpt(body, 5000), expected)

    def test_bold_cause_selects_actual_member_in_emitted_packet(self):
        path = "src/packed.py"
        url = f"https://raw.githubusercontent.com/{REPO}/{'a' * 40}/{path}"
        raw = (
            "# module preamble\n" * 180
            + "class PackedLinear:\n    def create_weights(self):\n        return 42\n"
            + "# unrelated region\n" * 160
            + "class PackedMoE:\n    def create_weights(self):\n        return 99\n"
        )
        body = (
            "Environment\n" + "diagnostics\n" * 700
            + "**Cause** (read in the shipped sources):\n"
            + "`PackedLinear.create_weights` installs the placeholder.\n"
            + "**Reproduction:**\n" + "arguments\n" * 400 + OWNER_TEXT
        )
        ctx = context.PublicContext(self.root / "literal-context")
        producer = self.producer(self.root / "literal-queue", ctx)
        source = issue_evidence(f"https://github.com/{REPO}/issues/1", "Report", body)
        with patch.object(ctx, "source_body", return_value=(url, raw)) as read:
            code = producer.issue_source(
                producer.config["repos"][0], {"commit": "a" * 40}, [path], source["text"],
            )
        self.assertEqual(read.call_count, 1)
        with patch.object(research, "lesson_suggestions", return_value={"status": "NO_MATCH"}):
            self.assertTrue(producer.emit(
                "literal", producer.config["repos"][0], [source, code], "issue_triage",
            ))
        with scout.connect(producer.root) as db:
            packet = json.loads(db.execute("SELECT packet FROM jobs").fetchone()[0])
        actual = packet["sources"][1]
        self.assertIn("requested_definition", actual)
        self.assertEqual(actual["requested_definition"]["name"], "create_weights")
        self.assertTrue(actual["requested_definition_complete"])
        self.assertIn("return 42", actual["text"])
        self.assertNotIn("return 99", actual["text"])
        self.assertLessEqual(len((scout.SYSTEM + scout.dumps(packet)).encode()), scout.MAX_INPUT_BYTES)

    def failure_body(self):
        return ("### Your current environment\n" + "startup diagnostics\n" * 700
                + "### Describe the bug\n"
                + "Startup fails in `capture_model()` after allocating the KV cache.\n"
                + "### Reproduction\n" + "reproduction details\n" * 300 + OWNER_TEXT)

    def test_middle_failure_section_retains_the_actual_failing_operation(self):
        result = issue_evidence("https://github.com/owner/project/issues/1", "Report", self.failure_body())
        self.assertIn("Startup fails in `capture_model()`", result["text"])
        self.assertTrue(result["text"].startswith("Report\n### Your current environment"))
        self.assertTrue(result["text"].endswith(OWNER_TEXT))
        self.assertEqual(len(result["text"]), 5000)
        self.assertTrue(result["truncated"])

    def test_emoji_bug_heading_keeps_the_literal_failure(self):
        text = self.failure_body().replace("### Describe the bug", "### 🐛 Describe the bug")
        result = issue_text_excerpt(text, 5000)
        self.assertIn("Startup fails in `capture_model()`", result)
        self.assertEqual(len(result), 5000)
        self.assertTrue(result.endswith(OWNER_TEXT))

    def test_empty_duplicate_failure_heading_does_not_hide_its_body(self):
        text = self.failure_body().replace(
            "### Describe the bug\n", "### Describe the bug\n\n### Describe the bug\n",
        )
        result = issue_text_excerpt(text, 5000)
        self.assertIn("Startup fails in `capture_model()`", result)
        self.assertEqual(len(result), 5000)

    def tail_fix_body(self, heading="Describe the bug"):
        return ("### Environment\n" + "startup diagnostics\n" * 560
                + f"### {heading}\n\n### {heading}\n"
                + "Failure description.\n" * 32
                + "RuntimeError: Workspace growth is not allowed after locking\n"
                + "### Analysis\n" + "analysis details\n" * 180
                + "### Suggested fix\nKEEP_THE_COMPLETE_AUTHOR_FIX\n"
                + "Preserve the separately measured transient peak.\n"
                + "### Further discussion\n" + "discussion details\n" * 35 + OWNER_TEXT)

    def test_work_already_in_tail_does_not_block_middle_failure(self):
        text = self.tail_fix_body()
        result = issue_text_excerpt(text, 5000)
        self.assertIn("Workspace growth is not allowed after locking", result)
        self.assertIn("### Suggested fix\nKEEP_THE_COMPLETE_AUTHOR_FIX", result)
        self.assertIn("Preserve the separately measured transient peak.", result)
        self.assertTrue(result.startswith("### Environment"))
        self.assertTrue(result.endswith(OWNER_TEXT))
        self.assertEqual(len(result), 5000)

    def test_repeated_section_windows_never_exceed_the_requested_budget(self):
        text = self.tail_fix_body("🐛\ufe0f Describe the bug")
        text = issue_text_excerpt(text, 5000)
        for limit in (5000, 3750, 2812, 2109, 1000, 512):
            with self.subTest(limit=limit):
                result = issue_text_excerpt(text, limit)
                self.assertLessEqual(len(result), limit)
                self.assertTrue(result.startswith("### Environment"))
                self.assertTrue(result.endswith(OWNER_TEXT))
                if limit >= 2812:
                    self.assertIn("Workspace growth is not allowed after locking", result)
                    self.assertIn("KEEP_THE_COMPLETE_AUTHOR_FIX", result)

    def test_duplicate_emoji_failure_with_tail_fix_survives_ingestion_and_packet(self):
        self.body = self.tail_fix_body("🐛 Describe the bug")
        self.test_page_and_full_issue_ingestion_keep_literal_tail_without_extra_fetch()
        self.test_initial_issue_packet_preserves_page_truncation_and_tail()
        self.test_actual_packet_budget_shrink_keeps_issue_tail_and_partial_marker()
        for queue in ("queue", "second"):
            with self.subTest(queue=queue), scout.connect(self.root / queue) as db:
                packet = json.loads(db.execute("SELECT packet FROM jobs").fetchone()[0])
            retained = packet["sources"][0]["text"]
            self.assertIn("Workspace growth is not allowed after locking", retained)
            self.assertIn("KEEP_THE_COMPLETE_AUTHOR_FIX", retained)

    def test_middle_failure_section_survives_page_and_packet_shrink(self):
        self.body = self.failure_body()
        self.test_page_and_full_issue_ingestion_keep_literal_tail_without_extra_fetch()
        self.test_actual_packet_budget_shrink_keeps_issue_tail_and_partial_marker()
        with scout.connect(self.root / "second") as db:
            packet = json.loads(db.execute("SELECT packet FROM jobs").fetchone()[0])
        self.assertIn("Startup fails in `capture_model()`", packet["sources"][0]["text"])

    def test_middle_failure_section_does_not_displace_a_proposed_fix(self):
        text = (self.failure_body() + "\n## Proposed fix\nKEEP_AUTHOR_PATCH\n"
                + "## Later logs\n" + "shutdown diagnostics\n" * 300 + OWNER_TEXT)
        result = issue_text_excerpt(text, 5000)
        self.assertIn("KEEP_AUTHOR_PATCH", result)
        self.assertNotIn("Startup fails in", result)
        self.assertTrue(result.endswith(OWNER_TEXT))

    def test_middle_failure_section_ignores_a_fenced_template(self):
        text = ("Environment\n" + "startup diagnostics\n" * 700
                + "```markdown\n### Describe the bug\nQUOTED_TEMPLATE\n```\n"
                + "### Observed behavior\nACTUAL_FAILURE\n### Logs\n"
                + "shutdown diagnostics\n" * 300 + OWNER_TEXT)
        result = issue_text_excerpt(text, 5000)
        self.assertIn("ACTUAL_FAILURE", result)
        self.assertNotIn("QUOTED_TEMPLATE", result)
        self.assertTrue(result.endswith(OWNER_TEXT))

    def test_fenced_heading_is_not_selected_instead_of_real_workaround(self):
        text = ("Environment\n" + "x" * 6500 + "\n```markdown\n## Patch\n"
                + "this is a quoted example, not the report section\n```\n"
                + "## Suggested fix\nACTUAL_SECTION\n## Logs\n" + "y" * 6500 + OWNER_TEXT)
        result = issue_text_excerpt(text, 5000)
        self.assertIn("ACTUAL_SECTION", result)
        self.assertNotIn("quoted example", result)
        self.assertTrue(result.endswith(OWNER_TEXT))

    def test_unrecognized_middle_heading_retains_existing_policy(self):
        text = "HEAD\n" + "x" * 6500 + "\n## Environment\n" + "y" * 6500 + OWNER_TEXT
        available = 5000 - len(OMISSION)
        tail = available // 3
        self.assertEqual(issue_text_excerpt(text, 5000), text[:available-tail] + OMISSION + text[-tail:])

    def test_small_budgets_and_already_visible_work_keep_existing_policy(self):
        texts = [self.work_body(), "## Proposed fix\nAlready in the prefix\n" + "x" * 8000 + OWNER_TEXT]
        for text, limit in ((texts[0], 128), (texts[0], 511), (texts[1], 5000)):
            with self.subTest(limit=limit):
                available = limit - len(OMISSION)
                tail = available // 3
                self.assertEqual(issue_text_excerpt(text, limit), text[:available-tail] + OMISSION + text[-tail:])

    def test_repeated_shrinks_remain_bounded_and_keep_untrusted_literal_work(self):
        text = self.work_body().replace("Minimal workaround tested locally", "Proposed fix (not yet tested)")
        for limit in (5000, 3750, 2200, 1000, 512):
            text = issue_text_excerpt(text, limit)
            self.assertLessEqual(len(text), limit)
            self.assertIn("Proposed fix (not yet tested)", text)
            self.assertIn("+ if boundary > maximum: continue", text)
            self.assertTrue(text.endswith(OWNER_TEXT))

    def test_workaround_survives_actual_packet_shrink_without_more_requests(self):
        self.body = self.work_body()
        self.test_actual_packet_budget_shrink_keeps_issue_tail_and_partial_marker()
        with scout.connect(self.root / "second") as db:
            packet = json.loads(db.execute("SELECT packet FROM jobs").fetchone()[0])
        self.assertIn("+ if boundary > maximum: continue", packet["sources"][0]["text"])

    def test_short_text_is_unchanged_and_claims_are_not_classified(self):
        text = "I do not plan to submit a PR."
        result = issue_evidence("https://github.com/owner/project/issues/1", "Report", text)
        self.assertEqual(result["text"], "Report\n" + text)
        self.assertFalse(result["truncated"])
        self.assertEqual(set(result), {"url", "text", "truncated", "issue_excerpt"})
        self.assertTrue(issue_evidence(result["url"], "Report", text, already_truncated=True)["truncated"])

    def test_long_unicode_text_keeps_both_ends_within_same_character_limit(self):
        text = "HEAD" + "界" * 8000 + OWNER_TEXT
        result = issue_text_excerpt(text, 5000)
        self.assertEqual(len(result), 5000)
        self.assertTrue(result.startswith("HEAD"))
        self.assertTrue(result.endswith(OWNER_TEXT))
        self.assertIn(OMISSION, result)
        for limit in (True, 0, 127, "5000"):
            with self.assertRaises(ValueError):
                issue_text_excerpt(text, limit)

    def test_prior_citations_keep_current_complete_lines_under_same_budget(self):
        policy = "Not a correctness promise: this is a proposed progress policy."
        owned = "I have not opened a repair PR yet; this work is still preliminary."
        text = "HEAD\n" + "x"*2900 + "\n"+policy+"\n" + "y"*1000 + "\n"+owned+"\n" + "z"*900+"TAIL"
        quotes = ["this is a proposed progress policy", "I have not opened a repair PR yet"]
        self.assertTrue(all(q not in issue_text_excerpt(text, 2109) for q in quotes))
        for limit in (2109, 1581, 1000):
            text = issue_text_excerpt(text, limit, quotes=quotes)
            self.assertLessEqual(len(text), limit)
            self.assertIn(policy, text)  # The negation/qualification is not removed.
            self.assertIn(owned, text)
            self.assertTrue(text.startswith("HEAD"))
            self.assertTrue(text.endswith("TAIL"))

    def test_missing_ambiguous_and_long_line_hints_do_not_invent_source(self):
        for text, quotes in (
            (self.body, ["a deleted author statement"]),
            (self.body+"\nrepeat\nrepeat\n", ["repeat"]),
            ("HEAD\n"+"x"*4000+"target"+"y"*4000+"\nTAIL", ["target"]),
            (self.body, [OMISSION.strip()]),
        ):
            with self.subTest(quotes=quotes):
                self.assertEqual(issue_text_excerpt(text, 1000, quotes=quotes),
                                 issue_text_excerpt(text, 1000))
        with self.assertRaises(ValueError): issue_text_excerpt(self.body, 1000, quotes="target")
        with self.assertRaises(ValueError): issue_text_excerpt(self.body, 1000, quotes=["x"]*6)

    def test_emit_only_preserves_citations_verified_in_both_parent_and_current_source(self):
        quote = "Current literal policy is not a correctness guarantee."
        body = "HEAD\n" + "x"*2900 + "\n"+quote+"\n" + "y"*1000 + "\nTAIL"
        source = issue_evidence(f"https://github.com/{REPO}/issues/1", "Report", body)
        parent = dict(id="root", root="root", depth=0, sources=[source],
                      analysis=json.dumps({"title":"policy", "evidence":[
                          {"url":source["url"],"quote":quote}]}))
        for index, current in enumerate((source, {**source,"text":source["text"].replace(quote,"DELETED")}, source)):
            root = self.root / str(index)
            producer = self.producer(root)
            # Force the actual emitter to shrink this report; retain the same
            # input cap and no Context/API reads or model call.
            packet = dict(name="",repo=REPO,question="",sources=[current])
            budget = len((scout.SYSTEM+scout.dumps(packet)).encode())+100
            with patch.object(scout,"MAX_INPUT_BYTES",budget), patch.object(
                research,"lesson_suggestions",return_value={"status":"NO_MATCH"}):
                actual_parent = parent if index < 2 else {
                    **parent, "sources":[{**source,"text":"No observed citation here."}]}
                self.assertTrue(producer.emit("child",producer.config["repos"][0],
                                             [current],"source_followup",parent=actual_parent))
            with scout.connect(root) as db:
                child=json.loads(db.execute("SELECT packet FROM jobs").fetchone()[0])
            self.assertLessEqual(len((scout.SYSTEM+scout.dumps(child)).encode()),budget)
            self.assertEqual(quote in child["sources"][0]["text"], index==0)
            self.assertTrue(child["sources"][0]["truncated"])

    def test_page_and_full_issue_ingestion_keep_literal_tail_without_extra_fetch(self):
        item = {"number": 1, "title": "Report", "body": self.body, "comments": 0,
                "user": {"login": "reporter", "email": "not-retained@example.com"}}
        calls = []
        def fetch(url, **kwargs):
            calls.append(url)
            if url == API:
                return json.dumps({"private": False, "visibility": "public", "full_name": REPO})
            if "/issues?" in url:
                return json.dumps([item])
            if url == API + "/issues/1":
                return json.dumps(item)
            if url == API + "/issues/1/timeline?per_page=50&page=1":
                return "[]"
            raise AssertionError(url)
        ctx = context.PublicContext(self.root / "context")
        with patch.object(context.scout, "fetch", side_effect=fetch):
            page = ctx.issue_page(REPO)
            source = ctx.issue_sources(REPO, 1)[0]
        self.assertTrue(page[0]["body"].endswith(OWNER_TEXT))
        self.assertTrue(page[0]["truncated"])
        self.assertTrue(source["text"].endswith(OWNER_TEXT))
        self.assertTrue(source["truncated"])
        self.assertEqual(page[0]['observed_author_login'], 'reporter')
        self.assertEqual(source['observed_author_login'], 'reporter')
        self.assertNotIn('user', page[0])
        self.assertEqual(len(calls), 4)  # Visibility, page, issue and bounded linked-work lookup.
        self.assertEqual(sum("/timeline?" in url for url in calls), 1)

    def test_initial_issue_packet_preserves_page_truncation_and_tail(self):
        ctx = Context()
        ctx.issue_page = lambda *a: [{"number": 1, "title": "Report", "body": issue_text_excerpt(self.body, 5000),
                                    "truncated": True, "observed_author_login": "reporter",
                                    "html_url": f"https://github.com/{REPO}/issues/1"}]
        producer = self.producer(self.root / "queue", ctx)
        with patch.object(research, "lesson_suggestions", return_value={"status": "NO_MATCH"}, create=True):
            self.assertTrue(producer.issue(producer.config["repos"][0], {}))
        with scout.connect(producer.root) as db:
            packet = json.loads(db.execute("SELECT packet FROM jobs").fetchone()[0])
        self.assertTrue(packet["sources"][0]["text"].endswith(OWNER_TEXT))
        self.assertTrue(packet["sources"][0]["truncated"])
        self.assertEqual(packet['sources'][0]['observed_author_login'], 'reporter')

    def test_actual_packet_budget_shrink_keeps_issue_tail_and_partial_marker(self):
        source = issue_evidence(f"https://github.com/{REPO}/issues/1", "Report", self.body)
        first = self.producer(self.root / "first")
        advice = patch.object(research, "lesson_suggestions", return_value={"status": "NO_MATCH"}, create=True)
        with advice:
            self.assertTrue(first.emit("first", first.config["repos"][0], [source], "issue_triage"))
        with scout.connect(first.root) as db:
            packet = json.loads(db.execute("SELECT packet FROM jobs").fetchone()[0])
        budget = len((scout.SYSTEM + scout.dumps(packet)).encode("utf-8")) - 1800
        second = self.producer(self.root / "second")
        with patch.object(scout, "MAX_INPUT_BYTES", budget), patch.object(research, "lesson_suggestions", return_value={"status": "NO_MATCH"}, create=True):
            self.assertTrue(second.emit("second", second.config["repos"][0], [source], "issue_triage"))
        with scout.connect(second.root) as db:
            actual = json.loads(db.execute("SELECT packet FROM jobs").fetchone()[0])
        self.assertLessEqual(len((scout.SYSTEM + scout.dumps(actual)).encode("utf-8")), budget)
        self.assertTrue(actual["sources"][0]["text"].endswith(OWNER_TEXT))
        self.assertIn(OMISSION, actual["sources"][0]["text"])
        self.assertTrue(actual["sources"][0]["truncated"])

    def test_collected_comment_tail_survives_packet_shrink(self):
        ctx = context.PublicContext(self.root / "comments")
        with patch.object(ctx, "_public"), patch.object(ctx, "_json", side_effect=[
            {"number": 1, "title": "Report", "body": "Failure", "comments": 1},
            [{"id": 2, "body": self.body, "user": {"login": "reporter"}}],
        ]) as read, patch.object(ctx, "issue_linked_pr_context", return_value={"sources": []}):
            sources = ctx.issue_sources(REPO, 1)
        self.assertEqual(read.call_count, 2)
        first = self.producer(self.root / "first-comment")
        with patch.object(research, "lesson_suggestions", return_value={"status": "NO_MATCH"}):
            self.assertTrue(first.emit("first", first.config["repos"][0], sources, "issue_triage"))
        with scout.connect(first.root) as db:
            packet = json.loads(db.execute("SELECT packet FROM jobs").fetchone()[0])
        budget = len(scout.build_prompt(scout.dumps(packet)).encode()) - 200
        second = self.producer(self.root / "second-comment")
        with patch.object(scout, "MAX_INPUT_BYTES", budget), patch.object(
            research, "lesson_suggestions", return_value={"status": "NO_MATCH"},
        ):
            self.assertTrue(second.emit("second", second.config["repos"][0], sources, "issue_triage"))
        with scout.connect(second.root) as db:
            actual = json.loads(db.execute("SELECT packet FROM jobs").fetchone()[0])
        comment = actual["sources"][1]
        self.assertLess(len(comment["text"]), 1200)
        self.assertTrue(comment["text"].endswith(OWNER_TEXT))
        self.assertTrue(comment["truncated"])
        self.assertEqual(comment["observed_author_login"], "reporter")
        self.assertLessEqual(len(scout.build_prompt(scout.dumps(actual)).encode()), budget)


class AuthorObservationTests(unittest.TestCase):
    def test_bounded_literal_logins_including_bots(self):
        for login in ('AbhiramVSA', 'adenzhou1350', 'some-contributor', 'github-actions[bot]'):
            item = dict(user=dict(login=login, type='User', email='omit@example.com'),
                        author_association='OWNER', body='I am a maintainer')
            self.assertEqual(observed_author(item), {'observed_author_login': login})

    def test_unknown_or_body_impersonation_never_supplies_a_login(self):
        for item in (None, [], {}, dict(body='Posted by adenzhou1350', actor={'login': 'other'}),
                     dict(user=None), dict(user='maintainer'), dict(user={})):
            self.assertEqual(observed_author(item), {})
        for login in ('', 'a' * 40, 'a\nowner', 'https://github.com/user', 'two users',
                      '用户', True, [], None):
            self.assertEqual(observed_author({'user': {'login': login}}), {})


if __name__ == "__main__":
    unittest.main()
