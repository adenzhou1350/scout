"""Offline frontier tests: no GitHub, credentials, Kimi, or GPU activity."""

import hashlib
import json
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import kimi_scout as scout
import kimi_scout_research as research
from kimi_scout_context import IssuePage


class Context:
    def __init__(self):
        self.calls = []
        self.revision = "a" * 40
        self.blob = "b" * 40
        self.issue_version = "first"

    def snapshot(self, repo, ref="main"):
        return {
            "commit": self.revision,
            "files": ["src/kernel.py", "tests/test_kernel.py"],
            "blobs": {"src/kernel.py": self.blob, "tests/test_kernel.py": "c" * 40},
        }

    def source(self, repo, commit, path, hints="", start=None, max_lines=120, request_hints=""):
        self.calls.append((repo, commit, path, start))
        start = start or 1
        if start > 10:
            raise ValueError("source start line is beyond end of file")
        return {
            "url": f"https://raw.githubusercontent.com/{repo}/{commit}/{path}",
            "text": f"{start}: kernel boundary {self.blob}",
            "total_lines": 10,
        }

    def issue_page(self, repo, page=1, *, sort="updated", labels=(), search_issues=False):
        if page > 1:
            return []
        return [
            {
                "number": 42,
                "title": "kernel.py boundary",
                "body": "src/kernel.py index",
                "updated_at": self.issue_version,
                "html_url": f"https://github.com/{repo}/issues/42",
            }
        ]

    def issue_sources(self, repo, number):
        return [
            {
                "url": f"https://github.com/{repo}/issues/{number}",
                "text": "Full public report kernel.py index",
            },
            {
                "url": f"https://github.com/{repo}/issues/{number}#issuecomment-1",
                "text": "More context",
            },
        ]

    def issue_linked_pr_context(self, repo, number):
        return {"sources": [], "status": "PARTIAL_TIMELINE", "search_exhaustive": False}

    def duplicate_sources(self, repo, title):
        return [
            {
                "url": f"https://github.com/{repo}/pull/3",
                "text": "Related existing implementation",
            }
        ]


class TemplateTests(unittest.TestCase):
    def test_idna_scope_matches_native_capacity_without_generated_tables(self):
        template = Path(__file__).resolve().parents[1] / "tests/fixtures/legacy-research-scope/research-wide.json"
        specs = [spec for spec in research.configuration(template)["repos"] if spec["repo"] == "kjd/idna"]
        self.assertEqual(len(specs), 1)
        spec = specs[0]
        self.assertEqual(spec["source_prefixes"], ["idna/core.py", "idna/codec.py", "idna/intranges.py", "idna/cli.py"])
        self.assertIs(spec["issue_intake"], False)
        self.assertTrue(spec["source_change_windows"])
        for boundary in ("passed6441", "free-threaded-only skip", "private GitHub advisory", "never truncate"):
            self.assertIn(boundary, spec["question"])

    def test_humanize_core_template_keeps_translation_and_native_limits(self):
        template = Path(__file__).resolve().parents[1] / "tests/fixtures/legacy-research-scope/research-wide.json"
        config = research.configuration(template)
        selected = [spec for spec in config["repos"] if spec["repo"] == "python-humanize/humanize"]
        self.assertEqual(len(selected), 1)
        spec = selected[0]
        self.assertEqual(spec["source_prefixes"], [
            "src/humanize/number.py", "src/humanize/time.py",
            "src/humanize/filesize.py", "src/humanize/lists.py",
        ])
        self.assertIn("112 SKIP", spec["question"])
        self.assertIn("localization, full Tox/coverage, lint, Linux", spec["question"])
        self.assertIn("separate paired native reproduction", spec["question"])


class ResearchTests(unittest.TestCase):
    def issue_update_fixture(self, updated="2026-11-11T03:00:00Z"):
        self.spec["issue_updated_since"] = "2026-11-11T03:00:00Z"
        item = self.context.issue_page("a/b")[0]
        item["updated_at"] = updated
        sources = self.context.issue_sources("a/b", item["number"])
        sources[0]["observed_report_updated_at"] = updated
        return item, sources

    def test_issue_update_boundary_validates_canonical_dates_and_order(self):
        for marker in (None, True, "2026-02-30T00:00:00Z", "2026-11-11", "2026-11-11T03:00:00+00:00"):
            with self.subTest(marker=marker):
                self.assertIsNone(research.issue_update_time(marker))
                value = json.loads(json.dumps(self.value))
                value["repos"][0]["issue_updated_since"] = marker
                self.config.write_text(json.dumps(value))
                with self.assertRaisesRegex(ValueError, "issue_updated_since"):
                    research.configuration(self.config)
        self.assertIsNotNone(research.issue_update_time("2026-11-11T03:00:00Z"))
        value["repos"][0].update(issue_updated_since="2026-11-11T03:00:00Z", issue_sort="created")
        self.config.write_text(json.dumps(value))
        with self.assertRaisesRegex(ValueError, "issue_updated_since"):
            research.configuration(self.config)

    def test_older_issue_page_stops_before_snapshot_detail_or_enqueue(self):
        item, _ = self.issue_update_fixture("2026-11-11T02:59:59Z")
        progress = {}
        with patch.object(self.context, "issue_page", return_value=[item]), patch.object(
            self.context, "snapshot", side_effect=AssertionError("old report needs no source")), patch.object(
            self.context, "issue_sources", side_effect=AssertionError("old report needs no detail")):
            self.assertFalse(self.producer.issue(self.spec, progress))
        self.assertEqual(self.jobs(), [])
        self.assertEqual(progress["issue_page"], 0)
        self.assertGreater(progress["issues_after"], time.time())
        self.assertFalse(self.producer.seen("issue:a/b:42:2026-11-11T02:59:59Z"))

    def dated_search_window(self):
        report, sources = self.issue_update_fixture("2026-11-12T01:00:00Z")
        self.spec.update(issue_required_labels=["bug"], issue_bug_title_fallback=True)
        report["labels"] = ["bug"]
        progress = {"source_cursor": 17}
        with patch.object(self.context, "issue_page", return_value=[]):
            self.assertFalse(self.producer.issue(self.spec, progress))
        progress.pop("issues_after", None)
        return progress, report, sources

    def test_dated_search_resumes_older_window_after_same_cooldown_with_overlap(self):
        progress, report, sources = self.dated_search_window()
        boundary = "2026-11-12T03:11:36Z"
        progress.update(issue_page=10, issue_search_oldest_updated=boundary)
        seen = f"issue:a/b:41:{boundary}"
        self.producer.remember(seen)
        with patch.object(self.context, "issue_page") as page:
            self.assertFalse(self.producer.issue(self.spec, progress))
        page.assert_not_called()
        self.assertEqual(progress.get("issue_search_before"), boundary)
        self.assertEqual(progress["issue_search_coverage"], "OLDER_WINDOW_PENDING")
        with patch.object(research.time, "time", return_value=progress["issues_after"] - 1), patch.object(self.context, "issue_page") as page:
            self.assertFalse(self.producer.issue(self.spec, progress))
        page.assert_not_called()
        overlap = {**report, "number": 41, "updated_at": boundary}
        with patch.object(research.time, "time", return_value=progress["issues_after"] + 1), patch.object(
            self.context, "issue_page", return_value=[overlap, report],
        ) as page, patch.object(self.context, "issue_sources", return_value=sources):
            self.assertTrue(self.producer.issue(self.spec, progress))
        page.assert_called_once_with("a/b", 1, search_issues=True, updated_before=boundary)
        self.assertEqual(len(self.jobs()), 1)
        self.assertTrue(self.producer.seen(seen))
        self.assertEqual(progress["source_cursor"], 17)

    def test_dated_search_end_or_cutoff_clears_only_temporal_window(self):
        for rows in ([], [{"updated_at": "2026-11-11T02:59:59Z"}]):
            with self.subTest(rows=rows):
                progress, _, _ = self.dated_search_window()
                progress.update(issue_search_before="2026-11-12T03:11:36Z",
                                issue_search_oldest_updated="2026-11-12T03:11:36Z")
                with patch.object(self.context, "issue_page", return_value=rows):
                    self.assertFalse(self.producer.issue(self.spec, progress))
                self.assertNotIn("issue_search_before", progress)
                self.assertNotIn("issue_search_oldest_updated", progress)
                self.assertEqual(progress["issue_page"], 0)
                self.assertEqual(progress["source_cursor"], 17)

    def test_dated_search_tied_or_missing_boundary_retains_uncertainty_and_cooldown(self):
        for oldest in (None, "2026-11-12T03:11:36Z"):
            with self.subTest(oldest=oldest):
                progress, _, _ = self.dated_search_window()
                progress.update(issue_page=10, issue_search_before="2026-11-12T03:11:36Z")
                if oldest:
                    progress["issue_search_oldest_updated"] = oldest
                with patch.object(self.context, "issue_page") as page:
                    self.assertFalse(self.producer.issue(self.spec, progress))
                page.assert_not_called()
                self.assertNotIn("issue_search_before", progress)
                self.assertEqual(progress["issue_search_coverage"], "PAGE_LIMIT_UNRESOLVED")
                self.assertGreater(progress["issues_after"], time.time())

    def test_issue_policy_change_discards_old_temporal_cursor(self):
        progress, _, _ = self.dated_search_window()
        progress.update(issue_search_before="2026-11-12T03:11:36Z",
                        issue_search_oldest_updated="2026-11-12T03:11:36Z")
        self.spec["issue_updated_since"] = "2026-11-12T00:00:00Z"
        with patch.object(self.context, "issue_page", return_value=[]) as page:
            self.assertFalse(self.producer.issue(self.spec, progress))
        page.assert_called_once_with("a/b", 1, search_issues=True)
        self.assertNotIn("issue_search_before", progress)
        self.assertEqual(progress["source_cursor"], 17)

    def test_search_resume_fetch_error_does_not_advance_cursor(self):
        progress, _, _ = self.dated_search_window()
        progress.update(issue_search_before="2026-11-12T03:11:36Z",
                        issue_search_oldest_updated="2026-11-12T03:11:36Z")
        before = dict(progress)
        with patch.object(self.context, "issue_page", side_effect=ValueError("incomplete public issue search")), self.assertRaisesRegex(ValueError, "incomplete public issue search"):
            self.producer.issue(self.spec, progress)
        self.assertEqual(progress, before)
        self.assertEqual(self.jobs(), [])

    def test_undated_search_keeps_existing_page_limit_without_time_resume(self):
        progress, _, _ = self.dated_search_window()
        self.spec.pop("issue_updated_since")
        progress.update(issue_updated_since=None, issue_page=10,
                        issue_search_oldest_updated="2026-11-12T03:11:36Z")
        with patch.object(self.context, "issue_page") as page:
            self.assertFalse(self.producer.issue(self.spec, progress))
        page.assert_not_called()
        self.assertNotIn("issue_search_before", progress)
        self.assertEqual(progress["issue_page"], 0)

    def test_fresh_head_can_admit_while_older_search_window_is_cooling_down(self):
        progress, report, sources = self.dated_search_window()
        self.spec["issue_refresh_head"] = True
        progress.update(issue_page=3, issue_search_before="2026-11-12T03:11:36Z",
                        issues_after=time.time() + 1800)
        before = dict(progress)
        with patch.object(self.context, "issue_page", return_value=[report]) as page, patch.object(
            self.context, "issue_sources", return_value=sources,
        ):
            self.assertTrue(self.producer.issue(self.spec, progress))
        page.assert_called_once_with("a/b", 1, search_issues=True)
        self.assertEqual({key: progress[key] for key in before}, before)
        self.assertEqual(len(self.jobs()), 1)
        self.assertGreater(progress["issue_head"]["issues_after"], time.time())

    def test_fresh_head_drains_one_bounded_page_without_another_fetch(self):
        progress, report, sources = self.dated_search_window()
        self.spec["issue_refresh_head"] = True
        progress.update(issue_search_before="2026-11-12T03:11:36Z",
                        issues_after=time.time() + 1800)
        second = {**report, "number": 43, "html_url": "https://github.com/a/b/issues/43"}
        def details(repo, number):
            return [{**sources[0], "url": f"https://github.com/a/b/issues/{number}",
                     "text": f"Public report {number} kernel.py index"}]
        with patch.object(self.context, "issue_page", return_value=[report, second]) as page, patch.object(
            self.context, "issue_sources", side_effect=details,
        ):
            self.assertTrue(self.producer.issue(self.spec, progress))
            self.assertEqual(len(progress["issue_head"]["issues"]), 1)
            self.assertTrue(self.producer.issue(self.spec, progress))
        page.assert_called_once_with("a/b", 1, search_issues=True)
        self.assertEqual(len(self.jobs()), 2)
        self.assertEqual(progress["issue_search_before"], "2026-11-12T03:11:36Z")
        self.assertEqual(progress["issue_head"]["issue_page"], 0)

    def test_seen_head_does_not_starve_the_old_window(self):
        progress, report, sources = self.dated_search_window()
        self.spec["issue_refresh_head"] = True
        boundary = "2026-11-12T03:11:36Z"
        progress.update(issue_page=0, issue_search_before=boundary)
        self.producer.remember(f"issue:a/b:{report['number']}:{report['updated_at']}")
        older = {**report, "number": 43, "html_url": "https://github.com/a/b/issues/43"}
        old_sources = [{**sources[0], "url": older["html_url"], "text": "Distinct old report kernel.py index"}]
        with patch.object(self.context, "issue_page", side_effect=[[report], [older]]) as page, patch.object(
            self.context, "issue_sources", return_value=old_sources,
        ):
            self.assertTrue(self.producer.issue(self.spec, progress))
        self.assertEqual(page.call_args_list, [
            unittest.mock.call("a/b", 1, search_issues=True),
            unittest.mock.call("a/b", 1, search_issues=True, updated_before=boundary),
        ])
        self.assertEqual(len(self.jobs()), 1)

    def test_empty_head_waits_fifteen_minutes_and_never_reads_page_two(self):
        progress, _, _ = self.dated_search_window()
        self.spec["issue_refresh_head"] = True
        now = time.time()
        progress.update(issue_search_before="2026-11-12T03:11:36Z", issues_after=now+3600)
        for elapsed, expected in [(0, 1), (899, 0), (900, 1)]:
            with patch.object(research.time, "time", return_value=now+elapsed), patch.object(
                self.context, "issue_page", return_value=[],
            ) as page:
                self.assertFalse(self.producer.issue(self.spec, progress))
            self.assertEqual(page.call_count, expected)
            if expected:
                page.assert_called_once_with("a/b", 1, search_issues=True)

    def test_failed_head_read_preserves_both_cursors(self):
        progress, _, _ = self.dated_search_window()
        self.spec["issue_refresh_head"] = True
        progress.update(issue_search_before="2026-11-12T03:11:36Z", issues_after=time.time()+1800)
        before = dict(progress)
        with patch.object(self.context, "issue_page", side_effect=ValueError("incomplete public issue search")), self.assertRaisesRegex(
            ValueError, "incomplete public issue search",
        ):
            self.producer.issue(self.spec, progress)
        self.assertEqual(progress, before)
        self.assertEqual(self.jobs(), [])

    def test_fresh_head_keeps_topic_filter_and_required_bug_label(self):
        progress, report, _ = self.dated_search_window()
        self.spec.update(issue_refresh_head=True, issue_topic={"labels": [], "title_terms": ["FP8"]})
        progress.update(issue_search_before="2026-11-12T03:11:36Z", issues_after=time.time()+1800)
        rows = [{**report, "title": "Engine startup", "body": "Environment FP8"},
                {**report, "number": 43, "labels": [], "title": "FP8 feature request"}]
        with patch.object(self.context, "issue_page", return_value=rows), patch.object(
            self.context, "issue_sources", side_effect=AssertionError("ineligible detail fetch"),
        ):
            self.assertFalse(self.producer.issue(self.spec, progress))
        self.assertEqual(self.jobs(), [])
        self.assertFalse(self.producer.seen(f"issue:a/b:{report['number']}:{report['updated_at']}"))

    def test_fresh_head_configuration_is_opt_in_and_requires_dated_issue_search(self):
        self.assertNotIn("issue_refresh_head", research.configuration(self.config)["repos"][0])
        base = {**self.value["repos"][0], "issue_refresh_head": True,
                "issue_updated_since": "2026-11-11T03:00:00Z", "issue_bug_title_fallback": True,
                "issue_required_labels": ["bug"]}
        self.value["repos"] = [base]
        self.config.write_text(json.dumps(self.value))
        self.assertTrue(research.configuration(self.config)["repos"][0]["issue_refresh_head"])
        for mutation in ({"issue_refresh_head": 1}, {"issue_intake": False},
                         {"issue_updated_since": None}, {"issue_bug_title_fallback": False},
                         {"issue_required_labels": ["bug", "quantization"]}):
            with self.subTest(mutation=mutation):
                self.value["repos"] = [{**base, **mutation}]
                self.config.write_text(json.dumps(self.value))
                with self.assertRaisesRegex(ValueError, "issue_refresh_head"):
                    research.configuration(self.config)

    def test_head_topic_reordering_preserves_buffer_but_policy_change_rechecks_it(self):
        progress, report, sources = self.dated_search_window()
        self.spec.update(issue_refresh_head=True,
                         issue_topic={"labels": [], "title_terms": ["MoE", "FP8"]})
        progress.update(issue_search_before="2026-11-12T03:11:36Z", issues_after=time.time()+1800)
        first = {**report, "title": "MoE engine error"}
        second = {**first, "number": 43, "html_url": "https://github.com/a/b/issues/43"}
        third = {**first, "number": 44, "html_url": "https://github.com/a/b/issues/44"}
        def details(repo, number):
            return [{**sources[0], "url": f"https://github.com/a/b/issues/{number}",
                     "text": f"Public report {number} kernel.py index"}]
        with patch.object(self.context, "issue_page", return_value=[first, second, third]), patch.object(
            self.context, "issue_sources", side_effect=details,
        ):
            self.assertTrue(self.producer.issue(self.spec, progress))
        self.spec["issue_topic"]["title_terms"] = ["fp8", "moe"]
        with patch.object(self.context, "issue_page", side_effect=AssertionError("buffer needs no read")), patch.object(
            self.context, "issue_sources", side_effect=details,
        ):
            self.assertTrue(self.producer.issue(self.spec, progress))
        self.spec["issue_topic"]["title_terms"] = ["FP4"]
        with patch.object(self.context, "issue_page", return_value=[]), patch.object(
            self.context, "issue_sources", side_effect=AssertionError("stale policy buffer"),
        ):
            self.assertFalse(self.producer.issue(self.spec, progress))
        self.assertEqual(len(self.jobs()), 2)
        self.assertFalse(self.producer.seen(f"issue:a/b:44:{report['updated_at']}"))

    def test_head_refresh_without_an_old_time_window_keeps_the_ordinary_single_read(self):
        progress, report, sources = self.dated_search_window()
        self.spec["issue_refresh_head"] = True
        with patch.object(self.context, "issue_page", return_value=[report]) as page, patch.object(
            self.context, "issue_sources", return_value=sources,
        ):
            self.assertTrue(self.producer.issue(self.spec, progress))
        page.assert_called_once_with("a/b", 1, search_issues=True)
        self.assertNotIn("issue_head", progress)

    def test_head_refresh_during_normal_cooldown_preserves_completed_window(self):
        progress, report, sources = self.dated_search_window()
        self.spec["issue_refresh_head"] = True
        progress.update(issues_after=time.time()+1800,
                        issue_search_coverage="UPDATE_BOUNDARY_OBSERVED")
        before = dict(progress)
        with patch.object(self.context, "issue_page", return_value=[report]) as page, patch.object(
            self.context, "issue_sources", return_value=sources,
        ):
            self.assertTrue(self.producer.issue(self.spec, progress))
        page.assert_called_once_with("a/b", 1, search_issues=True)
        self.assertEqual({key: progress[key] for key in before}, before)
        self.assertNotIn("issue_search_before", progress)

    def test_head_refresh_during_deeper_pagination_preserves_old_page(self):
        progress, report, sources = self.dated_search_window()
        self.spec["issue_refresh_head"] = True
        progress["issue_page"] = 3
        with patch.object(self.context, "issue_page", return_value=[report]) as page, patch.object(
            self.context, "issue_sources", return_value=sources,
        ):
            self.assertTrue(self.producer.issue(self.spec, progress))
        page.assert_called_once_with("a/b", 1, search_issues=True)
        self.assertEqual(progress["issue_page"], 3)

    def test_fresh_issue_packet_carries_latest_ownership_and_single_related_lookup(self):
        item, sources = self.issue_update_fixture()
        sources.append({"url": "https://github.com/a/b/issues/42#issuecomment-17",
                        "text": "I have implemented the fix in PR #99.",
                        "observed_author_login": "existing-author"})
        with patch.object(self.context, "issue_page", return_value=[item]), patch.object(
            self.context, "issue_sources", return_value=sources) as details, patch.object(
            self.context, "issue_linked_pr_context", side_effect=AssertionError("full reader already looks up linked work")):
            self.assertTrue(self.producer.issue(self.spec, {}))
            self.assertFalse(self.producer.issue(self.spec, {}))
        details.assert_called_once_with("a/b", 42)
        packet = json.loads(self.jobs()[0]["packet"])
        comment = next(s for s in packet["sources"] if s["url"].endswith("#issuecomment-17"))
        self.assertIn("implemented the fix", comment["text"])
        self.assertEqual(comment["observed_author_login"], "existing-author")
        self.assertEqual(packet["sources"][0]["observed_report_updated_at"], item["updated_at"])

    def test_stale_or_missing_detail_marker_never_reaches_source_or_paid_queue(self):
        item, sources = self.issue_update_fixture()
        for marker in (None, "2026-11-11T02:59:59Z", "invalid"):
            with self.subTest(marker=marker):
                sources[0]["observed_report_updated_at"] = marker
                progress = {}
                with patch.object(self.context, "issue_page", return_value=[item]), patch.object(
                    self.context, "issue_sources", return_value=sources), patch.object(
                    self.context, "source", side_effect=AssertionError("unbound detail needs no code")):
                    self.assertFalse(self.producer.issue(self.spec, progress))
                self.assertEqual(progress["issue_detail_markers_unavailable"], 1)
        self.assertEqual(self.jobs(), [])

    def test_boundary_change_preserves_source_cursor_and_prior_seen_keys(self):
        self.issue_update_fixture()
        self.producer.remember("preserved-source-identity")
        progress = {"issue_updated_since": "2026-11-10T03:00:00Z", "source_cursor": 123,
                    "issue_page": 9, "issues_after": time.time()+1000, "issues": [{"number": 9}]}
        with patch.object(self.context, "issue_page", return_value=[]) as page:
            self.assertFalse(self.producer.issue(self.spec, progress))
        page.assert_called_once_with("a/b", 1)
        self.assertEqual(progress["source_cursor"], 123)
        self.assertTrue(self.producer.seen("preserved-source-identity"))
        self.assertEqual(self.jobs(), [])

    def test_missing_page_update_marker_is_skipped_without_seen_or_detail_read(self):
        item, _ = self.issue_update_fixture()
        item.pop("updated_at")
        progress = {}
        with patch.object(self.context, "issue_page", return_value=[item]), patch.object(
            self.context, "issue_sources", side_effect=AssertionError("missing marker must not qualify")), patch.object(
            self.context, "snapshot", side_effect=AssertionError("missing marker needs no source")):
            self.assertFalse(self.producer.issue(self.spec, progress))
        self.assertEqual(progress["issue_update_markers_unavailable"], 1)
        self.assertEqual(self.jobs(), [])

    def test_fresh_but_unrelated_issue_keeps_topic_filter_before_detail(self):
        item, _ = self.issue_update_fixture()
        self.spec["issue_topic"] = {"labels": ["quantization"], "title_terms": ["fp8"]}
        with patch.object(self.context, "issue_page", return_value=[item]), patch.object(
            self.context, "issue_sources", side_effect=AssertionError("unrelated update needs no detail")), patch.object(
            self.context, "snapshot", side_effect=AssertionError("unrelated update needs no source")):
            self.assertFalse(self.producer.issue(self.spec, {}))
        self.assertEqual(self.jobs(), [])

    def test_refill_health_distinguishes_fetching_empty_wait_and_failure(self):
        rows = research.refill_health(
            {"a/running": 90},
            {"b/empty": 120, "c/failed": 110, "d/ready": 99},
            {
                "b/empty": {"last_outcome": "NO_NEW_EVIDENCE", "error_code": None},
                "c/failed": {"last_outcome": "ERROR", "error_code": "TimeoutError"},
            },
            100,
        )
        self.assertEqual([r["state"] for r in rows], ["FETCHING", "RETRY_WAIT", "ERROR_BACKOFF", "ELIGIBLE"])
        self.assertEqual(rows[0]["elapsed_seconds"], 10)
        self.assertEqual(rows[1]["retry_in_seconds"], 20)
        self.assertEqual(rows[2]["error_code"], "TimeoutError")
        self.assertNotIn("retry_in_seconds", rows[3])

    def test_refill_health_is_deterministic_nonmutating_and_clamps_age(self):
        active, ready, outcomes = {"a/b": 101}, {"a/b": 140}, {"a/b": {"last_outcome": "NEW_EVIDENCE"}}
        before = json.dumps([active, ready, outcomes], sort_keys=True)
        rows = research.refill_health(active, ready, outcomes, 100)
        self.assertEqual(rows, [{"repo": "a/b", "last_outcome": "NEW_EVIDENCE", "state": "FETCHING", "elapsed_seconds": 0}])
        self.assertEqual(json.dumps([active, ready, outcomes], sort_keys=True), before)
        self.assertEqual(research.refill_health({}, {}, {}, 100), [])

    def test_refill_error_code_does_not_expose_untrusted_error_text(self):
        self.assertEqual(
            research.refill_error_code(ValueError("public source exceeds read budget")),
            "ValueError:source_budget",
        )
        self.assertEqual(
            research.refill_error_code(ValueError("private URL or token text")),
            "ValueError:other",
        )

    def test_refill_sqlite_code_comes_from_native_metadata_without_error_text(self):
        with self.assertRaises(sqlite3.OperationalError) as raised:
            sqlite3.connect(self.root / 'absent-parent' / 'private.sqlite')
        expected = ('OperationalError:sqlite=14'
                    if getattr(raised.exception, 'sqlite_errorcode', None) == 14 else 'OperationalError')
        self.assertEqual(research.refill_error_code(raised.exception), expected)
        error = sqlite3.OperationalError('private URL or token text')
        for value in (True, -1, 1 << 31, 'secret', None):
            error.sqlite_errorcode = value
            self.assertEqual(research.refill_error_code(error), 'OperationalError')
        error.sqlite_errorcode = 14
        self.assertEqual(research.refill_error_code(error), 'OperationalError:sqlite=14')
        other = RuntimeError('private URL or token text')
        other.sqlite_errorcode = 14
        self.assertEqual(research.refill_error_code(other), 'RuntimeError')
        future = Future()
        future.set_exception(error)
        self.assertEqual(self.producer.finish_refill('a/b', future, {}),
                         (False, 'OperationalError:sqlite=14'))

    def test_single_producer_loop_reports_sqlite_code_on_backoff(self):
        error = sqlite3.OperationalError('private URL or token text')
        error.sqlite_errorcode = 14
        frames = []

        def publish(phase, **values):
            frames.append({'phase': phase, **values})
            if phase == 'BACKOFF':
                self.producer.halt.set()

        with patch.object(self.producer, 'tick', side_effect=error) as tick, patch.object(
            self.producer, 'publish', side_effect=publish,
        ), patch.object(self.producer, 'disk_paused', return_value=False):
            self.producer.loop()
        tick.assert_called_once()
        error_frame = next(row for row in frames if row['phase'] == 'BACKOFF')
        self.assertEqual(error_frame['error'], 'OperationalError:sqlite=14')
        self.assertNotIn('private', json.dumps(frames))

    def test_idle_refill_delay_ignores_expired_repository_deadlines(self):
        self.assertEqual(research.idle_refill_delay({"stale": 99}, 100), 30)
        self.assertEqual(research.idle_refill_delay({"stale": 99, "next": 102}, 100), 2)
        self.assertEqual(research.idle_refill_delay({"next": 200}, 100), 30)
        self.assertEqual(research.idle_refill_delay({}, 100), 30)

    def test_empty_repository_refills_back_off_without_delaying_new_evidence(self):
        self.assertEqual(
            [research.refill_retry_delay(False, None, n) for n in range(1, 8)],
            [5, 10, 20, 40, 80, 120, 120],
        )
        self.assertEqual(research.refill_retry_delay(True, None, 6), 0.2)
        self.assertEqual(
            research.refill_retry_delay(False, None, 6, cursor_advanced=True), 0.5
        )
        self.assertEqual(
            research.refill_retry_delay(False, "TimeoutError", 6, cursor_advanced=True),
            60,
        )
        self.assertEqual(research.refill_retry_delay(False, "TimeoutError", 6), 60)

    def test_issue_page_progress_does_not_trigger_empty_frontier_backoff(self):
        self.producer.config["refill_batch"] = 1
        eligible = self.context.issue_page("a/b")[0]
        pages = [IssuePage([], exhausted=False), IssuePage([eligible], exhausted=False)]
        delays = []
        original = research.refill_retry_delay

        def checked_delay(made, failure, empty, *, cursor_advanced=False):
            delays.append((made, cursor_advanced, empty))
            self.assertIsNone(failure)
            if not made:
                self.assertTrue(cursor_advanced, "A consumed issue page is not a dry frontier")
                self.assertEqual(original(made, failure, empty, cursor_advanced=True), 0.5)
            return 0

        def publish(*args, **kwargs):
            if self.jobs():
                (self.root / "STOP").write_text("offline test complete")

        with patch.object(self.context, "issue_page", side_effect=pages), patch.object(
            self.producer, "source_audit", return_value=False
        ), patch.object(self.producer, "followup", return_value=False), patch.object(
            self.producer, "publish", side_effect=publish
        ), patch.object(research, "refill_retry_delay", side_effect=checked_delay):
            self.producer.parallel_loop()
        self.assertEqual(len(self.jobs()), 1)
        self.assertEqual(json.loads(self.jobs()[0]["packet"])["focus_issue"], 42)
        self.assertEqual(delays[0], (False, True, 0))

    def test_issue_buffer_consumption_is_progress_but_poll_delay_alone_is_not(self):
        progress = {"source_cursor": 8, "issue_page": 2, "issues": [{"number": 1}]}
        before = research.refill_cursor(progress)
        progress["issues"].pop()
        self.assertNotEqual(research.refill_cursor(progress), before)
        before = research.refill_cursor(progress)
        progress["issues_after"] = time.time() + 1800
        self.assertEqual(research.refill_cursor(progress), before)

    def test_single_context_loop_continues_past_filtered_issue_page_without_idle_delay(self):
        self.producer.config["refill_batch"] = 1
        eligible = self.context.issue_page("a/b")[0]
        pages = [IssuePage([], exhausted=False), IssuePage([eligible], exhausted=False)]
        waits = []

        def publish(*args, **kwargs):
            if self.jobs():
                (self.root / "STOP").write_text("offline test complete")

        with patch.object(self.context, "issue_page", side_effect=pages), patch.object(
            self.producer, "source_audit", return_value=False
        ), patch.object(self.producer, "followup", return_value=False), patch.object(
            self.producer, "publish", side_effect=publish
        ), patch.object(self.producer.halt, "wait", side_effect=lambda seconds: waits.append(seconds)), patch.object(
            self.producer.refill_wake, "wait", side_effect=lambda seconds: waits.append(seconds)
        ):
            self.producer.loop()
        self.assertEqual(len(self.jobs()), 1)
        self.assertEqual(waits, [0.5, 0.2])

    def test_single_context_loop_retains_idle_wait_without_cursor_progress(self):
        waits = []

        def wait(seconds):
            waits.append(seconds)
            self.producer.halt.set()

        with patch.object(self.producer, "tick", return_value=False), patch.object(
            self.producer, "publish"
        ), patch.object(self.producer.halt, "wait", side_effect=wait), patch.object(
            self.producer.refill_wake, "wait", side_effect=wait
        ):
            self.producer.loop()
        self.assertEqual(waits, [5])

    def test_single_context_empty_frontier_backs_off_and_progress_resets_it(self):
        outcomes = iter([False] * 6 + ["advance", False, False, True, False])
        waits = []

        def tick():
            value = next(outcomes)
            if value == "advance":
                self.producer.state["repos"].setdefault("a/b", {})["source_cursor"] = 1
                return False
            return value

        def wait(seconds):
            waits.append(seconds)
            if len(waits) == 11:
                self.producer.halt.set()

        with patch.object(self.producer, "tick", side_effect=tick), patch.object(
            self.producer, "publish"
        ), patch.object(self.producer.halt, "wait", side_effect=wait), patch.object(
            self.producer.refill_wake, "wait", side_effect=wait
        ):
            self.producer.loop()
        self.assertEqual(waits, [5, 10, 20, 40, 80, 120, 0.5, 5, 10, 0.2, 5])

    def test_single_context_idle_backoff_preserves_repository_rotation(self):
        self.producer.config["repos"].append(dict(self.spec, repo="c/d"))
        self.producer.state["repos"].update({"a/b": {}, "c/d": {}})
        repos, waits = [], []

        def refill(spec, progress, first, batch_size=1):
            repos.append(spec["repo"])
            return False

        def wait(seconds):
            waits.append(seconds)
            if len(waits) == 6:
                self.producer.halt.set()

        with patch.object(self.producer, "refill", side_effect=refill), patch.object(
            self.producer, "publish"
        ), patch.object(self.producer.halt, "wait", side_effect=wait), patch.object(
            self.producer.refill_wake, "wait", side_effect=wait
        ):
            self.producer.loop()
        self.assertEqual(repos, ["a/b", "c/d"] * 3)
        self.assertEqual(waits, [5, 5, 5, 10, 10, 20])

    def test_single_context_deferred_rotation_is_not_an_empty_frontier(self):
        waits = []

        def wait(seconds):
            waits.append(seconds)
            if len(waits) == 3:
                self.producer.halt.set()

        with patch.object(self.producer, "tick", side_effect=[None, None, False]), patch.object(
            self.producer, "publish"
        ), patch.object(self.producer.halt, "wait", side_effect=wait), patch.object(
            self.producer.refill_wake, "wait", side_effect=wait
        ):
            self.producer.loop()
        self.assertEqual(waits, [5, 5, 5])

    def test_single_context_completion_wakes_empty_backoff(self):
        self.producer.issue(self.spec, {})
        row = self.jobs()[0]
        waiting, emitted, can_follow_up = threading.Event(), threading.Event(), threading.Event()
        original_publish, original_emit = self.producer.publish, self.producer.emit

        def refill(spec, progress, first, batch_size=1):
            return self.producer.followup(spec, progress) if can_follow_up.is_set() else False

        def publish(phase, **kwargs):
            original_publish(phase, **kwargs)
            if phase == "WAITING_FOR_NEW_EVIDENCE":
                waiting.set()

        def emit(*args, **kwargs):
            made = original_emit(*args, **kwargs)
            if made:
                emitted.set()
            return made

        with patch.object(self.producer, "refill", side_effect=refill), patch.object(
            self.producer, "publish", side_effect=publish
        ), patch.object(self.producer, "emit", side_effect=emit), patch.object(
            research, "refill_retry_delay", return_value=120
        ):
            self.producer.start()
            try:
                self.assertTrue(waiting.wait(2))
                self.finish(row)
                can_follow_up.set()
                self.assertTrue(self.producer.notify_completion(dict(job_id=row["id"], state="REVIEW")))
                self.assertTrue(emitted.wait(2), "Completion must wake the single-context idle wait")
            finally:
                self.producer.stop()
        self.assertEqual(len(self.jobs()), 2)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        scout.initialize(self.root)
        self.config = self.root / "config.json"
        self.value = {
            "objective": "Find falsifiable public leads",
            "queue_target": 4,
            "repos": [
                {
                    "repo": "a/b",
                    "source_prefixes": ["src/"],
                    "question": "Check boundaries",
                }
            ],
        }
        self.config.write_text(json.dumps(self.value), encoding="utf-8")
        self.context = Context()
        self.producer = research.ResearchProducer(
            self.root, self.config, context=self.context
        )
        self.spec = self.value["repos"][0]

    def jobs(self):
        with scout.connect(self.root) as db:
            return list(db.execute("SELECT * FROM jobs ORDER BY created"))

    def test_initial_issue_exposes_ambiguous_logger_filenames_without_more_reads(self):
        # Real intake family: a serving report's startup.py log basename
        # selected the benchmark module, although four observed paths share it.
        paths = [
            "vllm/benchmarks/startup.py",
            "vllm/benchmarks/sweep/startup.py",
            "vllm/entrypoints/cli/benchmark/startup.py",
            "vllm/entrypoints/common/startup.py",
        ]
        report = {
            "number": 51, "title": "Qwen W8A8 slow on AVX2 CPU",
            "body": "vllm serve model\n(APIServer) INFO [startup.py:38] startup banner",
            "updated_at": "logger-first", "html_url": "https://github.com/a/b/issues/51",
        }
        snapshot = {"commit": self.context.revision, "files": paths}
        with (
            patch.object(self.context, "issue_page", return_value=[report]),
            patch.object(self.context, "snapshot", return_value=snapshot),
        ):
            self.assertTrue(self.producer.issue(self.spec, {}))
        packet = json.loads(self.jobs()[-1]["packet"])
        self.assertEqual(len(self.context.calls), 1)
        self.assertEqual(self.context.calls[0][2], paths[0])
        self.assertEqual(len(packet["sources"]), 2)
        self.assertTrue(packet["sources"][-1]["url"].endswith("/" + paths[0]))
        choices = packet.get("observed_source_choices", {})
        self.assertEqual(set(choices.get("paths", [])), set(paths))
        self.assertEqual(choices["commit"], self.context.revision)
        self.assertIn("not source text", choices["scope"])
        self.assertIn("reachability", choices["scope"])
        self.assertLessEqual(len(json.dumps(choices["paths"]).encode()), 1600)

    def test_initial_issue_weak_words_stay_in_focus_but_literal_callers_survive(self):
        snapshot = {"files": ["examples/ray/scale.py", "src/quant_scale.py",
                              "outside/consumer.py", "outside/scale.py"]}
        self.assertEqual(research.relevant_paths(
            snapshot, "KV scale failure", spec=self.spec, weak_prefixes=["src/"],
        ), [])
        for hints in ("outside/consumer.py", "consumer.py", "from outside.consumer import run"):
            with self.subTest(hints=hints):
                self.assertIn("outside/consumer.py", research.relevant_paths(
                    snapshot, hints, spec=self.spec, weak_prefixes=["src/"],
                ))
        # Follow-up callers that do not opt in retain their current lookup.
        self.assertIn("examples/ray/scale.py", research.relevant_paths(
            snapshot, "KV scale failure", spec=self.spec,
        ))

    def test_initial_issue_keeps_unique_and_qualified_source_quiet(self):
        first = "vllm/benchmarks/startup.py"
        actual = "vllm/entrypoints/common/startup.py"
        for label, paths, body in [
            ("unique", [first], "[startup.py:38] banner"),
            ("qualified", [first, actual], actual + ":38 banner"),
        ]:
            with self.subTest(label=label):
                self.context.calls.clear()
                report = {
                    "number": 52, "title": "CPU startup",
                    "body": body, "updated_at": label,
                    "html_url": "https://github.com/a/b/issues/52",
                }
                with (
                    patch.object(self.context, "issue_page", return_value=[report]),
                    patch.object(self.context, "snapshot", return_value={
                        "commit": self.context.revision, "files": paths,
                    }),
                ):
                    self.assertTrue(self.producer.issue(self.spec, {}))
                packet = json.loads(self.jobs()[-1]["packet"])
                self.assertNotIn("observed_source_choices", packet)
                self.assertEqual(len(self.context.calls), 1)
                self.assertEqual(self.context.calls[0][2], first if label == "unique" else actual)

    def test_initial_issue_does_not_fetch_outside_focus_for_a_lone_scale_word(self):
        report = {"number": 42, "title": "KV scale failure", "body": "Quantized loading fails",
                  "updated_at": "first", "html_url": "https://github.com/a/b/issues/42"}
        snapshot = {"commit": self.context.revision,
                    "files": ["examples/ray/scale.py", "src/quantization.py"]}
        with (patch.object(self.context, "issue_page", return_value=[report]),
              patch.object(self.context, "snapshot", return_value=snapshot)):
            self.assertTrue(self.producer.issue(self.spec, {}))
        self.assertEqual(self.context.calls, [])
        packet = json.loads(self.jobs()[0]["packet"])
        self.assertEqual(packet["research"]["stage"], "issue_triage")
        self.assertEqual([s["url"] for s in packet["sources"]], [report["html_url"]])

    def test_initial_issue_menu_does_not_overrule_source_identity_or_definition(self):
        paths = ["src/startup.py", "src/cli/startup.py"]
        snapshot = {"commit": self.context.revision, "files": paths}
        prefix = f"https://raw.githubusercontent.com/a/b/{self.context.revision}/"
        first = {"url": prefix + paths[0], "text": "first source"}
        for label, hints, source in [
            ("different revision", "startup.py", {**first, "url": first["url"].replace(
                self.context.revision, "c" * 40)}),
            ("resolved declaration", "startup.py", {**first, "requested_definition": {
                "name": "Config", "start_line": 1}}),
            ("selected alternative", "startup.py", {**first, "url": prefix + paths[1]}),
            ("stem only", "startup failed", first),
            ("longer filename", "not_startup.py", first),
            ("qualified suffix", "`cli/startup.py`", {**first, "url": prefix + paths[1]}),
        ]:
            with self.subTest(label=label):
                matches = [paths[1], paths[0]] if label == "qualified suffix" else paths
                self.assertIsNone(research.ambiguous_issue_source_choices(
                    snapshot, self.spec, matches, hints, source,
                ))
        self.assertEqual(self.context.calls, [])

    def test_module_alias_member_survives_followup_without_replaying_parent(self):
        import hashlib

        raw = "import src.base as mk\nraise AssertionError('not executable input')\n"
        primary, target = "src/kernel.py", "src/base.py"
        data = raw.encode()
        snapshot = {"commit": self.context.revision,
                    "files": [primary, target, "src/__init__.py"],
                    "blobs": {primary: hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()}}
        source = {"url": f"https://raw.githubusercontent.com/a/b/{self.context.revision}/{primary}",
                  "text": "1: import src.base as mk", "start_line": 1, "end_line": 1,
                  "total_lines": 2, "truncated": True}
        self.spec["followup_import_context"] = True
        self.producer.emit("module-import", self.spec, [source], "source_audit")
        row = self.jobs()[0]
        result = json.dumps({"analysis": {"decision": "needs_context", "title": "Base contract",
                            "next_check": "definition(mk.Experts.supports)"}})
        with scout.connect(self.root) as db:
            db.execute("UPDATE jobs SET state='NEEDS_CONTEXT',result=?,finished=? WHERE id=?",
                       (result, time.time(), row["id"]))
        with patch.object(self.context, "snapshot", return_value=snapshot), patch.object(
            self.context, "cached_source_text", side_effect=lambda repo, rev, path:
                raw if path == primary else None, create=True,
        ), patch.object(self.context, "source", wraps=self.context.source) as read:
            self.assertTrue(self.producer.followup(self.spec, {}))
        target_reads = [c for c in read.call_args_list
                        if c.kwargs.get("path", c.args[2] if len(c.args) > 2 else None) == target]
        self.assertEqual(len(target_reads), 1, read.call_args_list)
        self.assertEqual(target_reads[0].kwargs["request_hints"], "definition(Experts.supports)")
        self.assertLessEqual(len(read.call_args_list), 2)
        self.assertEqual(len(self.jobs()), 2)
        parent = next(j for j in self.jobs() if j["id"] == row["id"])
        self.assertEqual(parent["state"], "NEEDS_CONTEXT")
        self.assertEqual(parent["result"], result)

    def test_deferred_method_alias_target_survives_followup_import_hop(self):
        import hashlib

        raw = ("class Config:\n    def choose(self):\n"
               "        from .contracts import Schema as Alias\n"
               "        return Alias.from_config({})\n")
        primary = "src/kernel.py"
        target = "src/contracts.py"
        snapshot = {"commit": self.context.revision, "files": [primary, target],
                    "blobs": {primary: hashlib.sha1(
                        b"blob " + str(len(raw.encode())).encode() + b"\0" + raw.encode()
                    ).hexdigest(), target: "c" * 40}}
        source = {"url": f"https://raw.githubusercontent.com/a/b/{self.context.revision}/{primary}",
                  "text": "1: class Config:", "start_line": 1, "end_line": 1,
                  "total_lines": 5, "truncated": True}
        self.spec["followup_import_context"] = True
        self.producer.emit("method-import", self.spec, [source], "source_audit")
        row = self.jobs()[0]
        with scout.connect(self.root) as db:
            db.execute("UPDATE jobs SET state='NEEDS_CONTEXT',result=?,finished=? WHERE id=?",
                       (json.dumps({"analysis": {"decision": "needs_context",
                          "title": "Missing consumer", "hypothesis": "Unverified",
                          "next_check": "definition(Alias.from_config)"}}), time.time(), row["id"]))

        with patch.object(self.context, "snapshot", return_value=snapshot), patch.object(
            self.context, "cached_source_text", side_effect=lambda repo, rev, path:
                raw if path == primary else None, create=True,
        ), patch.object(self.context, "source", wraps=self.context.source) as read:
            self.assertTrue(self.producer.followup(self.spec, {}))
        target_reads = [c for c in read.call_args_list
                        if c.kwargs.get("path", c.args[2] if len(c.args) > 2 else None) == target]
        self.assertEqual(len(target_reads), 1)
        self.assertEqual(target_reads[0].kwargs["request_hints"], "definition(Schema.from_config)")
        self.assertLessEqual(len(read.call_args_list), 2)
        self.assertEqual(len(self.jobs()), 2)
        with scout.connect(self.root) as db:
            self.assertEqual(db.execute("SELECT state FROM jobs WHERE id=?", (row["id"],)).fetchone()[0],
                             "NEEDS_CONTEXT")

    def test_free_alias_followup_uses_exported_definition_not_target_homonym(self):
        import hashlib

        from kimi_scout_context import PublicContext

        primary, target = "src/kernel.py", "src/contracts.py"
        raw = "from .contracts import exported_name as local_name\n"
        target_raw = (
            "def local_name():\n    return 'unrelated homonym'\n\n"
            "def exported_name():\n    return 'selected export'\n"
        )
        snapshot = {"commit": self.context.revision, "files": [primary, target],
                    "blobs": {p: hashlib.sha1(
                        b"blob " + str(len(s.encode())).encode() + b"\0" + s.encode()
                    ).hexdigest() for p, s in [(primary, raw), (target, target_raw)]}}
        source = {"url": f"https://raw.githubusercontent.com/a/b/{self.context.revision}/{primary}",
                  "text": "1: from .contracts import exported_name as local_name",
                  "start_line": 1, "end_line": 1, "total_lines": 2, "truncated": True}
        self.spec["followup_import_context"] = True
        self.producer.emit("free-alias-import", self.spec, [source], "source_audit")
        row = self.jobs()[0]
        with scout.connect(self.root) as db:
            db.execute("UPDATE jobs SET state='NEEDS_CONTEXT',result=?,finished=? WHERE id=?",
                       (json.dumps({"analysis": {"decision": "needs_context",
                          "title": "Missing definition", "hypothesis": "Unverified",
                          "next_check": "definition(local_name) in kernel.py"}}),
                        time.time(), row["id"]))
        before = dict(self.jobs()[0])
        reader = PublicContext.__new__(PublicContext)
        native_source = self.context.source

        def read_source(repo, revision, path, **kwargs):
            if path != target:
                return native_source(repo, revision, path, **kwargs)
            with patch.object(reader, "source_body", return_value=(
                f"https://raw.githubusercontent.com/{repo}/{revision}/{path}", target_raw,
            ), create=True):
                return reader.source(repo, revision, path, **kwargs)

        with patch.object(self.context, "snapshot", return_value=snapshot), patch.object(
            self.context, "cached_source_text", side_effect=lambda repo, rev, path:
                {primary: raw, target: target_raw}.get(path), create=True,
        ), patch.object(self.context, "source", side_effect=read_source) as read:
            self.assertTrue(self.producer.followup(self.spec, {}))
        self.assertLessEqual(len(read.call_args_list), 2)
        rows = self.jobs()
        self.assertEqual(len(rows), 2)
        self.assertEqual(dict(rows[0]), before)
        packet = json.loads(rows[1]["packet"])
        selected = next(s for s in packet["sources"] if s["url"].endswith("/" + target))
        self.assertEqual(selected["requested_definition"]["name"], "exported_name")
        self.assertTrue(selected["requested_definition_complete"])
        self.assertIn("selected export", selected["text"])
        self.assertNotIn("unrelated homonym", selected["text"])

    def test_supplied_static_package_reexport_reaches_leaf_in_existing_read_budget(self):
        import hashlib

        from kimi_scout_context import PublicContext

        primary, package, target = (
            "src/kernel.py", "src/contracts/__init__.py", "src/contracts/core.py",
        )
        raw = "from .contracts import API as local_name\n"
        package_raw = "from .core import exported_name as API\n__all__ = ['API']\n"
        target_raw = (
            "def local_name():\n    return 'unrelated homonym'\n\n"
            "def exported_name():\n    return 'selected export'\n"
        )
        bodies = {primary: raw, package: package_raw, target: target_raw}
        snapshot = {"commit": self.context.revision, "files": list(bodies), "blobs": {
            path: hashlib.sha1(b"blob " + str(len(body.encode())).encode() + b"\0"
                              + body.encode()).hexdigest() for path, body in bodies.items()
        }}
        prefix = f"https://raw.githubusercontent.com/a/b/{self.context.revision}/"
        sources = [
            {"url": prefix + primary, "text": "1: " + raw.strip(), "start_line": 1,
             "end_line": 1, "total_lines": 2, "truncated": True},
            {"url": prefix + package, "text": "1: " + package_raw, "start_line": 1,
             "end_line": 2, "total_lines": 2, "truncated": False},
        ]
        self.spec["followup_import_context"] = True
        self.producer.emit("static-reexport", self.spec, sources, "source_audit")
        row = self.jobs()[0]
        with scout.connect(self.root) as db:
            db.execute("UPDATE jobs SET state='NEEDS_CONTEXT',result=?,finished=? WHERE id=?",
                       (json.dumps({"analysis": {"decision": "needs_context",
                          "title": "Missing leaf", "hypothesis": "Unverified",
                          "next_check": "definition(local_name) in kernel.py"}}),
                        time.time(), row["id"]))
        before = dict(self.jobs()[0])
        reader = PublicContext.__new__(PublicContext)

        def read_source(repo, revision, path, **kwargs):
            with patch.object(reader, "source_body", return_value=(
                prefix + path, bodies[path],
            ), create=True):
                return reader.source(repo, revision, path, **kwargs)

        with patch.object(self.context, "snapshot", return_value=snapshot), patch.object(
            self.context, "cached_source_text", side_effect=lambda repo, pin, path:
                bodies.get(path), create=True,
        ), patch.object(self.context, "source", side_effect=read_source) as read:
            self.assertTrue(self.producer.followup(self.spec, {}))
        self.assertLessEqual(len(read.call_args_list), 2)
        self.assertNotIn(package, [c.kwargs.get("path", c.args[2] if len(c.args) > 2 else None)
                                   for c in read.call_args_list])
        rows = self.jobs()
        self.assertEqual(dict(rows[0]), before)
        selected = next((s for s in json.loads(rows[1]["packet"])["sources"]
                         if s["url"] == prefix + target), None)
        self.assertIsNotNone(selected)
        self.assertEqual(selected["requested_definition"]["name"], "exported_name")
        self.assertTrue(selected["requested_definition_complete"])
        self.assertNotIn("unrelated homonym", selected["text"])

    def test_named_test_import_reaches_the_pinned_followup_without_an_extra_slot(self):
        import hashlib

        primary, target = "tests/test_helper.py", "pkg/helper.py"
        raw = "from pkg.helper import original as alias\ndef test_x():\n    assert alias()\n"
        body = raw.encode()
        snapshot = {"commit": self.context.revision, "files": [primary, target],
                    "blobs": {primary: hashlib.sha1(
                        b"blob " + str(len(body)).encode() + b"\0" + body).hexdigest(),
                        target: "c" * 40}}
        source = {"url": f"https://raw.githubusercontent.com/a/b/{self.context.revision}/{primary}",
                  "text": "3:     assert alias()", "start_line": 3, "end_line": 3,
                  "total_lines": 3, "truncated": True}
        self.spec["followup_import_context"] = True
        self.producer.emit("test-import", self.spec, [source], "source_audit")
        row = self.jobs()[0]
        with scout.connect(self.root) as db:
            db.execute("UPDATE jobs SET state='NEEDS_CONTEXT',result=?,finished=? WHERE id=?",
                (json.dumps({"analysis": {"decision": "needs_context", "title": "Missing default",
                    "hypothesis": "Unverified", "next_check":
                    "definition(alias) for test_x in tests/test_helper.py"}}), time.time(), row["id"]))
        with patch.object(self.context, "snapshot", return_value=snapshot), patch.object(
            self.context, "cached_source_text", side_effect=lambda repo, rev, path:
                raw if path == primary else None, create=True,
        ), patch.object(self.context, "source", wraps=self.context.source) as read:
            self.assertTrue(self.producer.followup(self.spec, {}))
        target_reads = [call for call in read.call_args_list if call.kwargs.get("path") == target]
        self.assertEqual(len(target_reads), 1)
        self.assertEqual(target_reads[0].kwargs["request_hints"], "definition(original)")
        self.assertLessEqual(len(read.call_args_list), 2)
        self.assertEqual(len(self.jobs()), 2)

    def test_channel_restriction_reaches_paid_packet_without_blocking_research(self):
        settings = {
            "pull_request_creation_policy": "collaborators_only",
            "viewer_can_push": False, "observed_at": "first",
        }
        with patch.object(
            self.context, "observed_repository_settings", return_value=settings, create=True,
        ) as observed:
            self.assertTrue(self.producer.issue(self.spec, {}))
        observed.assert_called_once_with("a/b")
        self.assertEqual(json.loads(self.jobs()[0]["packet"])["repository_settings"], settings)
        # A changed channel observation alone must not buy another research call.
        settings["observed_at"] = "later"
        with patch.object(
            self.context, "observed_repository_settings", return_value=settings, create=True,
        ):
            self.assertFalse(self.producer.issue(self.spec, {}))
        self.assertEqual(len(self.jobs()), 1)

    def finish(self, row, decision="lead"):
        with scout.connect(self.root) as db:
            db.execute(
                "UPDATE jobs SET state=?,result=?,finished=? WHERE id=?",
                (
                    "REVIEW" if decision == "lead" else "NO_LEAD",
                    json.dumps(
                        {
                            "analysis": {
                                "title": "kernel.py issue",
                                "next_check": "src/kernel.py boundary",
                            }
                        }
                    ),
                    time.time(),
                    row["id"],
                ),
            )

    def assert_followup_query(self, name, title, expected, *, source=None, next_check=None):
        source = source or {
            "url": f"https://raw.githubusercontent.com/a/b/{'a' * 40}/src/kernel.py",
            "text": f"10: def {name}(\n11:     x,\n12: ):\n13:     return x",
            "requested_definition": {"name": name, "start_line": 10},
        }
        self.producer.emit("definition-anchor", self.spec, [source], "source_audit")
        root = self.jobs()[0]
        self.finish(root)
        with scout.connect(self.root) as db:
            result = json.loads(db.execute("SELECT result FROM jobs WHERE id=?", (root["id"],)).fetchone()[0])
            result["analysis"]["title"] = title
            if next_check is not None:
                result["analysis"]["next_check"] = next_check
            db.execute("UPDATE jobs SET result=? WHERE id=?", (json.dumps(result), root["id"]))
        with patch.object(self.context, "source", return_value=source), patch.object(
            self.context, "duplicate_sources", wraps=self.context.duplicate_sources
        ) as lookup:
            self.assertTrue(self.producer.followup(self.spec, {}))
        lookup.assert_called_once_with("a/b", expected)

    def test_followup_related_work_uses_visible_title_mentioned_definition(self):
        self.assert_followup_query("unpermute", "MoE unpermute 确定性分配", "unpermute")

    def test_followup_related_work_keeps_qualified_method_hint(self):
        self.assert_followup_query("update", "OneToOne.update 一次性输入", "OneToOne.update")

    def test_followup_related_work_uses_visible_cpp_method_hint(self):
        source = {
            "url": f"https://raw.githubusercontent.com/a/b/{'a' * 40}/src/storage.cpp",
            "text": "583: void StorageBackend::RemoveAll() {\n584: }",
        }
        self.assert_followup_query("RemoveAll", "非 eviction 模式 RemoveAll 漏删", "RemoveAll", source=source)

    def test_followup_related_work_uses_explicit_source_bound_next_check(self):
        self.assert_followup_query(
            "get_moe_wna16_block_config", "CUDA WNA16 block configuration error",
            "get_moe_wna16_block_config",
            next_check="definition(get_moe_wna16_block_config) before a CPU witness",
        )

    def assert_requested_source_priority(self, request, expected, observed=False):
        report = {
            "url": "https://github.com/a/b/issues/42",
            "text": "Log: cmd/format.go:100 and cmd/format_test.go; also pkg/meta/sql.go",
        }
        sources = [report]
        if observed:
            sources.append({
                "url": f"https://raw.githubusercontent.com/a/b/{self.context.revision}/cmd/format.go",
                "text": "Previously supplied format implementation",
            })
        self.producer.emit("source-priority", self.spec, sources, "issue_triage")
        root = self.jobs()[0]
        self.finish(root)
        with scout.connect(self.root) as db:
            result = {"analysis": {
                "title": "Directory metadata report",
                "hypothesis": "Unverified directory lifetime",
                "decision": "needs_context",
                "next_check": request,
            }}
            db.execute("UPDATE jobs SET result=? WHERE id=?",
                       (json.dumps(result), root["id"]))
        files = ["cmd/format.go", "cmd/format_test.go", "pkg/meta/sql.go"]
        with (
            patch.object(self.context, "snapshot", return_value={
                "commit": self.context.revision, "files": files,
            }),
            patch.object(self.context, "issue_sources", return_value=[report]),
        ):
            self.assertTrue(self.producer.followup(self.spec, {}))
        self.assertEqual([call[2] for call in self.context.calls], expected)
        packet = json.loads(self.jobs()[-1]["packet"])
        raw_sources = [s for s in packet["sources"]
                       if "raw.githubusercontent.com" in s["url"]]
        self.assertEqual(len(raw_sources), 2)
        self.assertTrue(all(f"/{self.context.revision}/" in s["url"]
                            for s in raw_sources))

    def test_explicit_requested_path_precedes_incidental_report_log(self):
        self.assert_requested_source_priority(
            "Inspect SetAttr in `pkg/meta/sql.go` before another reproduction plan",
            ["pkg/meta/sql.go", "cmd/format.go"],
        )

    def test_explicit_requested_filename_precedes_incidental_report_log(self):
        self.assert_requested_source_priority(
            "Inspect sql.go for the missing inode contract",
            ["pkg/meta/sql.go", "cmd/format.go"],
        )

    def test_requested_implementation_keeps_existing_companion_test_read(self):
        self.assert_requested_source_priority(
            "Inspect SetAttr in pkg/meta/sql.go",
            ["pkg/meta/sql.go", "cmd/format_test.go"], observed=True,
        )

    def test_generic_request_does_not_override_existing_path_ranking(self):
        self.assert_requested_source_priority(
            "Inspect sql handling and directory lifetime",
            ["cmd/format.go", "cmd/format_test.go"],
        )

    def test_unobserved_request_does_not_create_a_fetch_target(self):
        self.assert_requested_source_priority(
            "Inspect missing/private.go or other/pkg/meta/sql.go.bak",
            ["cmd/format.go", "cmd/format_test.go"],
        )

    def test_short_file_skips_past_eof_and_dedups_restart(self):
        progress = self.producer.state["repos"].setdefault("a/b", {})
        self.assertTrue(self.producer.source_audit(self.spec, progress))
        self.assertFalse(self.producer.source_audit(self.spec, progress))
        self.producer.save()
        again = research.ResearchProducer(self.root, self.config, context=self.context)
        self.assertFalse(again.source_audit(self.spec, again.state["repos"]["a/b"]))

    def test_incomplete_tree_does_not_mark_source_sweep_complete(self):
        progress = {}
        snapshot = {**self.context.snapshot("a/b"), "truncated": True}
        with patch.object(self.context, "snapshot", return_value=snapshot):
            with self.assertRaisesRegex(ValueError, "requires a complete Git tree"):
                self.producer.source_audit(self.spec, progress)
        self.assertNotIn("last_sweep_commit", progress)
        self.assertFalse(self.context.calls)

        with patch.object(self.context, "snapshot", return_value={**snapshot, "scope_complete": True}):
            self.assertTrue(self.producer.source_audit(self.spec, progress))

    def long_audit_source(self, repo, commit, path, hints="", start=None,
                          max_lines=120, request_hints=""):
        self.context.calls.append((repo, commit, path, start))
        start = start or 1
        if start > 4000:
            raise ValueError("source start line is beyond end of file")
        end = min(4000, start + max_lines - 1)
        return {
            "url": f"https://raw.githubusercontent.com/{repo}/{commit}/{path}",
            "text": "\n".join(f"{i}: value += 1" for i in range(start, end + 1)),
            "start_line": start, "end_line": end, "total_lines": 4000,
        }

    def test_explicit_source_locations_use_existing_window_budget_and_keys(self):
        self.spec.update(source_windows=2, source_start_lines={"src/kernel.py": [1201, 2401]})
        progress = {}
        with patch.object(self.context, "source", side_effect=self.long_audit_source):
            self.assertTrue(self.producer.source_audit(self.spec, progress))
            self.assertTrue(self.producer.source_audit(self.spec, progress))
            self.assertFalse(self.producer.source_audit(self.spec, progress))
        sources = [json.loads(row["packet"])["sources"][0] for row in self.jobs()]
        self.assertEqual([s["start_line"] for s in sources], [1201, 2401])
        self.assertEqual([s["end_line"] - s["start_line"] + 1 for s in sources], [120, 120])
        with scout.connect(self.root) as db:
            keys = {r[0] for r in db.execute("SELECT key FROM research_seen")}
        for start in (1201, 2401):
            self.assertIn(f"source:a/b:src/kernel.py:{self.context.blob}:{start}", keys)
        self.assertEqual(progress["source_start_lines"], self.spec["source_start_lines"])

    def test_fewer_explicit_locations_preserve_next_file_prefix_and_restart(self):
        self.spec.update(source_windows=4, source_start_lines={"src/alpha.py": [1201]})
        self.config.write_text(json.dumps(self.value))
        snapshot = {"commit": self.context.revision,
                    "files": ["src/alpha.py", "src/beta.py"],
                    "blobs": {"src/alpha.py": "a" * 40, "src/beta.py": "b" * 40}}
        progress = self.producer.state["repos"].setdefault("a/b", {})
        with patch.object(self.context, "snapshot", return_value=snapshot), patch.object(
            self.context, "source", side_effect=self.long_audit_source,
        ):
            self.assertTrue(self.producer.source_audit(self.spec, progress))
            self.finish(self.jobs()[0], "no_lead")  # Consume it; keep the four-job admission limit.
            self.producer.save()
            again = research.ResearchProducer(self.root, self.config, context=self.context)
            resumed = again.state["repos"]["a/b"]
            for _ in range(4):
                self.assertTrue(again.source_audit(self.spec, resumed))
            self.assertFalse(again.source_audit(self.spec, resumed))
            again.save()
            final = research.ResearchProducer(self.root, self.config, context=self.context)
            self.assertFalse(final.source_audit(self.spec, final.state["repos"]["a/b"]))
        sources = [json.loads(row["packet"])["sources"][0] for row in self.jobs()]
        self.assertEqual([s["start_line"] for s in sources if "/src/alpha.py" in s["url"]], [1201])
        self.assertEqual([s["start_line"] for s in sources if "/src/beta.py" in s["url"]], [1, 121, 241, 361])
        self.assertEqual(len(self.context.calls), 5)

    def test_unused_explicit_slots_do_not_create_reads_or_seen_keys(self):
        self.spec.update(source_windows=32, source_start_lines={"src/kernel.py": [1201]})
        progress = {}
        with patch.object(self.context, "source", side_effect=self.long_audit_source):
            self.assertTrue(self.producer.source_audit(self.spec, progress))
            self.assertFalse(self.producer.source_audit(self.spec, progress))
        # Ignore the ordinary companion test read; the implementation has one slot.
        self.assertEqual([c[3] for c in self.context.calls if c[2] == "src/kernel.py"], [1201])
        with scout.connect(self.root) as db:
            keys = [row[0] for row in db.execute("SELECT key FROM research_seen WHERE key LIKE 'source:%'")]
        self.assertEqual(keys, [f"source:a/b:src/kernel.py:{self.context.blob}:1201"])

    def test_reducing_explicit_locations_does_not_rebuy_an_existing_window(self):
        self.spec.update(source_windows=2, source_start_lines={"src/kernel.py": [1201, 2401]})
        progress = {}
        with patch.object(self.context, "source", side_effect=self.long_audit_source):
            self.assertTrue(self.producer.source_audit(self.spec, progress))
            self.assertTrue(self.producer.source_audit(self.spec, progress))
            self.spec["source_start_lines"] = {"src/kernel.py": [2401]}
            self.assertFalse(self.producer.source_audit(self.spec, progress))
        self.assertEqual(len(self.jobs()), 2)

    def changed_window_context(self, *, cold=False, missing=False, change_line=2111):
        old, current = "a" * 40, "d" * 40
        before = [f"value_{i} = {i}" for i in range(1, 2147)]
        after = list(before)
        after[change_line - 1] = f"changed_value = {change_line}"
        def blob(lines):
            import hashlib
            data = "\n".join(lines).encode()
            return hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()

        class CachedContext(Context):
            def __init__(inner):
                super().__init__()
                inner.warm = not cold
                inner.cache_reads = []
                inner.original_text = "\n".join(before)
                inner.changed_text = "\n".join(after)
                inner.base_blob = blob(before)

            def snapshot(inner, repo, ref="main"):
                commit = old if ref == old else current
                return {"commit": commit, "files": ["src/kernel.py"],
                        "blobs": {"src/kernel.py": blob(before if commit == old else after)}}

            def cached_source_text(inner, repo, commit, path):
                inner.cache_reads.append((repo, commit, path))
                if missing or (commit == current and not inner.warm):
                    return None
                return "\n".join(before if commit == old else after)

            def source(inner, repo, commit, path, hints="", start=None, max_lines=120, **kwargs):
                inner.calls.append((repo, commit, path, start))
                inner.warm = True
                lines = before if commit == old else after
                end = min(len(lines), start - 1 + max_lines)
                return {"url": f"https://raw.githubusercontent.com/{repo}/{commit}/{path}",
                        "text": "\n".join(f"{i+1}: {lines[i]}" for i in range(start-1, end)),
                        "start_line": start, "end_line": end, "total_lines": len(lines)}

        self.spec["source_change_windows"] = True
        self.producer.context = self.context = CachedContext()
        return {"last_sweep_commit": old}

    def test_cached_change_windows_keep_head_and_reach_late_boundary_with_same_budget(self):
        progress = self.changed_window_context()
        for _ in range(3):
            self.assertTrue(self.producer.source_audit(self.spec, progress))
        self.assertFalse(self.producer.source_audit(self.spec, progress))
        self.assertEqual([x[3] for x in self.context.calls], [1, 2081, 121])
        packets = [json.loads(x["packet"]) for x in self.jobs()]
        self.assertEqual(len(packets), 3)
        self.assertIn("2111: changed_value = 2111", packets[1]["sources"][0]["text"])
        plan = packets[1]["research"]["frontier"]["window_selection"]
        self.assertEqual(plan["starts"], [1, 2081, 121])
        self.assertEqual(plan["selection"], "CHANGED_ENVELOPE")
        self.assertEqual(plan["changed_new_start"], 2111)
        # The late window reaches EOF; the remaining earlier slot still runs.
        self.assertEqual(packets[1]["sources"][0]["end_line"], 2146)
        self.assertEqual(packets[2]["sources"][0]["start_line"], 121)
        self.assertEqual([p['sources'][0]['source_change_context']['relation'] for p in packets],
                         ['OUTSIDE_CHANGE_ENVELOPE', 'OVERLAPS_CHANGE_ENVELOPE', 'OUTSIDE_CHANGE_ENVELOPE'])
        self.assertIn('source_change_context', scout.build_prompt(self.jobs()[2]['packet']))

    def test_cached_change_windows_fill_only_current_cache_through_ordinary_read(self):
        progress = self.changed_window_context(cold=True)
        self.assertTrue(self.producer.source_audit(self.spec, progress))
        self.assertTrue(self.producer.source_audit(self.spec, progress))
        self.assertEqual([x[3] for x in self.context.calls], [1, 2081])
        # Two paired-cache checks, header read, two provenance checks, and one
        # optional edge-completion cache read per final packet. Public source()
        # acquisitions above remain exactly the two ordinary current reads.
        self.assertEqual(sum(x[1] == "a" * 40 for x in self.context.cache_reads), 4)
        self.assertEqual(sum(x[1] == "d" * 40 for x in self.context.cache_reads), 7)
        self.assertEqual(progress["source_priority"]["window_plans"]["src/kernel.py"]["selection"],
                         "CHANGED_ENVELOPE")

    def test_cached_in_prefix_boundary_is_second_and_keeps_all_original_windows(self):
        progress = self.changed_window_context(change_line=601)
        self.spec['source_windows'] = 12
        progress['source_windows'] = 12
        for _ in range(12):
            self.assertTrue(self.producer.source_audit(self.spec, progress))
            self.finish(self.jobs()[-1])
        self.assertFalse(self.producer.source_audit(self.spec, progress))
        starts = [x[3] for x in self.context.calls]
        self.assertEqual(starts[:3], [1, 601, 121])
        self.assertEqual(set(starts), {1 + i * 120 for i in range(12)})
        self.assertEqual(len(self.jobs()), 12)
        self.assertIn('601: changed_value = 601', json.loads(self.jobs()[1]['packet'])['sources'][0]['text'])

    def test_changed_window_policy_upgrade_rewinds_partial_cursor_without_replaying_seen(self):
        progress = self.changed_window_context(change_line=601)
        self.spec['source_windows'] = 12
        progress['source_windows'] = 12
        self.assertTrue(self.producer.source_audit(self.spec, progress))
        snapshot = self.context.snapshot('a/b')
        source = self.context.source('a/b', snapshot['commit'], 'src/kernel.py', start=121)
        key = f"source:a/b:src/kernel.py:{snapshot['blobs']['src/kernel.py']}:121"
        self.assertTrue(self.producer.emit(key, self.spec, [source], 'source_audit'))
        historical = [dict(row) for row in self.jobs()]
        # An in-flight v1 frontier has already delivered head and second prefix.
        progress['source_cursor'] = 2
        priority = progress['source_priority']
        import hashlib
        priority['scope'] = hashlib.sha256(scout.dumps(
            [12, ['src/kernel.py'], 'cached_changed_envelope_v1']).encode()).hexdigest()
        plan = priority['window_plans']['src/kernel.py']
        plan.update(policy='cached_changed_envelope_v1', starts=[1 + i * 120 for i in range(12)])
        self.assertTrue(self.producer.source_audit(self.spec, progress))
        self.assertEqual(self.context.calls[-1][3], 601)
        self.assertEqual([dict(row) for row in self.jobs()][:2], historical)
        self.assertEqual(len(self.jobs()), 3)
        for row in self.jobs():
            self.finish(row)
        for _ in range(9):
            self.assertTrue(self.producer.source_audit(self.spec, progress))
            self.finish(self.jobs()[-1])
        self.assertFalse(self.producer.source_audit(self.spec, progress))
        jobs = self.jobs()
        starts = [json.loads(row['packet'])['sources'][0]['start_line'] for row in jobs]
        self.assertEqual(len(jobs), 12)
        self.assertEqual(set(starts), {1 + i * 120 for i in range(12)})

    def test_cached_change_windows_missing_pair_never_fetches_base_source(self):
        progress = self.changed_window_context(missing=True)
        for _ in range(3):
            self.assertTrue(self.producer.source_audit(self.spec, progress))
        self.assertEqual([x[3] for x in self.context.calls], [1, 121, 241])
        self.assertTrue(all(x[1] == "d" * 40 for x in self.context.calls))
        plan = progress["source_priority"]["window_plans"]["src/kernel.py"]
        self.assertEqual(plan["selection"], "CACHED_PAIR_UNAVAILABLE")

    def test_cached_change_windows_are_opt_in_and_manual_locations_override(self):
        for mode in ("disabled", "manual"):
            with self.subTest(mode=mode):
                progress = self.changed_window_context()
                if mode == "disabled":
                    self.spec["source_change_windows"] = False
                    expected = [1, 121, 241]
                else:
                    self.spec["source_start_lines"] = {"src/kernel.py": [1201, 1801, 2011]}
                    expected = [1201, 1801, 2011]
                for _ in range(3):
                    self.producer.source_audit(self.spec, progress)
                self.assertEqual([x[3] for x in self.context.calls], expected)
                # Existing audit-header lookup may read the current cache.
                # This opt-in route must not acquire/read a base in either mode.
                self.assertTrue(all(x[1] == "d" * 40 for x in self.context.cache_reads))
                for row in self.jobs():
                    self.finish(row)

    def test_cached_change_windows_persist_cursor_and_do_not_replay_delivered_sources(self):
        progress = self.changed_window_context()
        self.producer.state["repos"]["a/b"] = progress
        self.config.write_text(json.dumps(self.value))
        self.assertTrue(self.producer.source_audit(self.spec, progress))
        self.assertTrue(self.producer.source_audit(self.spec, progress))
        historical = [dict(x) for x in self.jobs()]
        self.producer.save()
        resumed = research.ResearchProducer(self.root, self.config, context=self.context)
        again = resumed.state["repos"]["a/b"]
        self.assertTrue(resumed.source_audit(self.spec, again))
        self.assertFalse(resumed.source_audit(self.spec, again))
        self.assertEqual([dict(x) for x in self.jobs()][:2], historical)
        self.assertEqual([x[3] for x in self.context.calls], [1, 2081, 121])

    def test_cached_change_windows_reuse_verified_same_blob_at_an_older_read_revision(self):
        progress = self.changed_window_context()
        previous_read = "f" * 40
        blob = self.context.base_blob
        source = {"url": f"https://raw.githubusercontent.com/a/b/{previous_read}/src/kernel.py",
                  "text": "1: value_1 = 1"}
        self.assertTrue(self.producer.emit(f"source:a/b:src/kernel.py:{blob}:2081",
                                          self.spec, [source], "source_audit"))
        # Global sweep base aaaa has no raw cache: that file was last actually
        # read at ffff. Only a verified matching Git blob may substitute for it.
        def cached(repo, commit, path):
            if commit == previous_read:
                return self.context.original_text
            if commit == "d" * 40:
                return self.context.changed_text
            return None
        self.context.cached_source_text = cached
        self.assertTrue(self.producer.source_audit(self.spec, progress))
        self.assertTrue(self.producer.source_audit(self.spec, progress))
        packet = json.loads(self.jobs()[-1]["packet"])
        plan = packet["research"]["frontier"]["window_selection"]
        self.assertEqual(plan["selection"], "CHANGED_ENVELOPE")
        self.assertEqual(plan["base_source_commit"], previous_read)
        self.assertEqual(plan["base_blob"], blob)
        self.assertEqual(packet["research"]["frontier"]["base_commit"], "a" * 40)
        self.assertEqual([x[3] for x in self.context.calls], [1, 2081])
        with scout.connect(self.root) as db:
            query = db.execute(
                "EXPLAIN QUERY PLAN SELECT s.job FROM research_seen s "
                "WHERE s.key>=? AND s.key<? ORDER BY s.key LIMIT 32",
                (f"source:a/b:src/kernel.py:{blob}:", f"source:a/b:src/kernel.py:{blob}:\uffff"),
            ).fetchall()
        self.assertTrue(any("SEARCH" in r[3] and "key>" in r[3] for r in query))

    def test_cached_blob_reference_crosses_one_uncached_full_window_set(self):
        self.changed_window_context()
        blob = self.context.base_blob
        missing, available = "b" * 40, "f" * 40
        prefix = f"source:a/b:src/kernel.py:{blob}:"
        for revision, start in ((missing, 1000), (available, 9999)):
            source = {"url": f"https://raw.githubusercontent.com/a/b/{revision}/src/kernel.py",
                      "text": f"{start}: distinct supplied window"}
            self.assertTrue(self.producer.emit(prefix + str(start), self.spec,
                                              [source], "source_audit"))
        first = self.jobs()[0]["id"]
        with scout.connect(self.root) as db:
            db.executemany("INSERT INTO research_seen(key,job) VALUES (?,?)",
                           [(prefix + str(start), first) for start in range(1001, 1032)])
        calls = []

        def reader(repo, revision, path):
            calls.append((repo, revision, path))
            return self.context.original_text if revision == available else None

        self.assertEqual(
            self.producer.cached_blob_reference(self.spec, "src/kernel.py", blob, reader),
            (self.context.original_text, available),
        )
        self.assertEqual(calls, [("a/b", missing, "src/kernel.py"),
                                 ("a/b", available, "src/kernel.py")])
        # A bounded lookup still abstains if all 128 inspected rows refer to
        # an uncached revision; it must not walk the remaining key range.
        with scout.connect(self.root) as db:
            db.executemany("INSERT INTO research_seen(key,job) VALUES (?,?)",
                           [(prefix + str(start), first) for start in range(1032, 1128)])
        calls.clear()
        self.assertEqual(self.producer.cached_blob_reference(
            self.spec, "src/kernel.py", blob, reader), (None, None))
        self.assertEqual(calls, [("a/b", missing, "src/kernel.py")])

    def test_cached_blob_reference_still_checks_at_most_four_revisions(self):
        self.changed_window_context()
        blob = self.context.base_blob
        with scout.connect(self.root) as db:
            for index in range(1, 6):
                source = {"url": f"https://raw.githubusercontent.com/a/b/{index:040x}/src/kernel.py",
                          "text": f"{index}: different supplied window"}
                db.execute("INSERT INTO jobs(id,name,packet,state,created) VALUES (?,?,?,?,?)",
                           (str(index), "cached reference", json.dumps({"sources": [source]}),
                            "NO_LEAD", index))
                db.execute("INSERT INTO research_seen(key,job) VALUES (?,?)",
                           (f"source:a/b:src/kernel.py:{blob}:{index}", str(index)))
        calls = []

        def reader(repo, revision, path):
            calls.append(revision)
            return self.context.original_text if revision == f"{5:040x}" else None

        self.assertEqual(self.producer.cached_blob_reference(
            self.spec, "src/kernel.py", blob, reader), (None, None))
        self.assertEqual(calls, [f"{index:040x}" for index in range(1, 5)])

    def test_cached_change_windows_reject_cache_text_with_wrong_blob_identity(self):
        progress = self.changed_window_context()
        self.context.cached_source_text = lambda *args: "unrelated cached source"
        self.assertTrue(self.producer.source_audit(self.spec, progress))
        plan = progress["source_priority"]["window_plans"]["src/kernel.py"]
        self.assertEqual(plan["selection"], "CACHED_PAIR_UNAVAILABLE")
        self.assertEqual(plan["starts"], [1, 121, 241])

    def test_cached_change_window_upgrade_does_not_replay_a_completed_revision(self):
        progress = self.changed_window_context()
        self.spec["source_change_windows"] = False
        for _ in range(3):
            self.assertTrue(self.producer.source_audit(self.spec, progress))
        self.assertFalse(self.producer.source_audit(self.spec, progress))
        historical = [dict(x) for x in self.jobs()]
        self.spec["source_change_windows"] = True
        progress["sources_after"] = 0
        self.assertFalse(self.producer.source_audit(self.spec, progress))
        self.assertEqual([dict(x) for x in self.jobs()], historical)
        self.assertEqual([x[3] for x in self.context.calls], [1, 121, 241])

    def test_cached_blob_reference_skips_bad_urls_and_rejects_wrong_bytes(self):
        self.changed_window_context()
        blob = self.context.base_blob
        source = {"url": f"https://raw.githubusercontent.com/a/b/{'f' * 40}/src/kernel.py",
                  "text": "1: value_1 = 1"}
        self.producer.emit(f"source:a/b:src/kernel.py:{blob}:1", self.spec, [source], "source_audit")
        calls = []

        def reader(*args):
            calls.append(args)
            return "wrong Git blob"

        self.assertEqual(self.producer.cached_blob_reference(self.spec, "src/kernel.py", blob, reader),
                         (None, None))
        self.assertEqual(len(calls), 1)
        with scout.connect(self.root) as db:
            packet = json.loads(self.jobs()[0]["packet"])
            packet["sources"][0]["url"] = "https://[bad/"
            db.execute("UPDATE jobs SET packet=?", (json.dumps(packet),))
        calls.clear()
        self.assertEqual(self.producer.cached_blob_reference(self.spec, "src/kernel.py", blob, reader),
                         (None, None))
        self.assertEqual(calls, [])

    def test_changed_source_locations_reopen_without_resetting_seen_prefixes(self):
        self.spec["source_windows"] = 2
        progress = {}
        with patch.object(self.context, "source", side_effect=self.long_audit_source):
            for _ in range(2):
                self.assertTrue(self.producer.source_audit(self.spec, progress))
            self.assertFalse(self.producer.source_audit(self.spec, progress))
            self.spec["source_start_lines"] = {"src/kernel.py": [1201, 2401]}
            for _ in range(2):
                self.assertTrue(self.producer.source_audit(self.spec, progress))
            self.assertFalse(self.producer.source_audit(self.spec, progress))
            self.spec.pop("source_start_lines")
            self.assertFalse(self.producer.source_audit(self.spec, progress))
        self.assertEqual(len(self.jobs()), 4)
        self.assertEqual([json.loads(r["packet"])["sources"][0]["start_line"]
                          for r in self.jobs()], [1, 121, 1201, 2401])

    def test_explicit_source_locations_persist_restart_and_report_selection(self):
        self.spec.update(source_windows=2, source_start_lines={"src/kernel.py": [1201, 2401]})
        self.config.write_text(json.dumps(self.value))
        self.producer = research.ResearchProducer(self.root, self.config, context=self.context)
        progress = self.producer.state["repos"].setdefault("a/b", {})
        with patch.object(self.context, "source", side_effect=self.long_audit_source):
            self.assertTrue(self.producer.source_audit(self.spec, progress))
            self.producer.save()
            again = research.ResearchProducer(self.root, self.config, context=self.context)
            progress = again.state["repos"]["a/b"]
            self.assertTrue(again.source_audit(self.spec, progress))
            self.assertFalse(again.source_audit(self.spec, progress))
            again.publish("READY")
        published = json.loads((self.root/"research.json").read_text())
        self.assertEqual(published["goals"][0]["source_start_lines"], self.spec["source_start_lines"])
        self.assertEqual(len(self.jobs()), 2)

    def test_explicit_beyond_eof_location_never_wraps_to_prefix(self):
        self.spec.update(source_windows=2, source_start_lines={"src/kernel.py": [5001, 6001]})
        with patch.object(self.context, "source", side_effect=self.long_audit_source):
            self.assertFalse(self.producer.source_audit(self.spec, {}))
        self.assertEqual(len(self.jobs()), 0)
        self.assertEqual(self.context.calls, [("a/b", self.context.revision, "src/kernel.py", 5001)])

    def test_source_audit_uses_component_test_instead_of_same_basename(self):
        source = "src/cron/store/read-only.ts"
        related = "src/cron/store/read-only.test.ts"
        unrelated = "src/channels/plugins/read-only.test.ts"
        files = [unrelated, source, related]
        snapshot = {
            "commit": self.context.revision,
            "files": files,
            "blobs": {path: self.context.blob for path in files},
        }
        # Freeze the reviewed implementation, not its lexically earlier test.
        self.spec["source_prefixes"] = [source]
        with patch.object(self.context, "snapshot", return_value=snapshot):
            self.assertTrue(self.producer.source_audit(self.spec, {}))
        self.assertEqual([call[2] for call in self.context.calls], [source, related])
        packet = json.loads(self.jobs()[0]["packet"])
        self.assertEqual(len(packet["sources"]), 2)
        self.assertTrue(packet["sources"][1]["url"].endswith(related))

    def test_source_audit_omits_sibling_component_when_no_local_test_exists(self):
        source = "src/cron/store/read-only.ts"
        unrelated = "src/channels/plugins/read-only.test.ts"
        files = [unrelated, source]
        snapshot = {
            "commit": self.context.revision,
            "files": files,
            "blobs": {path: self.context.blob for path in files},
        }
        self.spec["source_prefixes"] = [source]
        with patch.object(self.context, "snapshot", return_value=snapshot):
            self.assertTrue(self.producer.source_audit(self.spec, {}))
        self.assertEqual([call[2] for call in self.context.calls], [source])
        self.assertEqual(len(json.loads(self.jobs()[0]["packet"])["sources"]), 1)

    def test_source_admission_records_shadow_action_before_model_result(self):
        self.assertTrue(self.producer.source_audit(self.spec, {}))
        with scout.connect(self.root) as db:
            job = db.execute("SELECT id,state,packet,result FROM jobs").fetchone()
            shadow = db.execute(
                "SELECT * FROM research_action_shadow WHERE job_id=?", (job["id"],)
            ).fetchone()
            self.assertEqual(job["state"], "PENDING")
            self.assertIsNone(job["result"])
            self.assertEqual(
                shadow["suggested_action"], "CHECK_TEST_AND_DOWNSTREAM_CONTRACT"
            )
            self.assertEqual(shadow["source_commit"], self.context.revision)
            self.assertEqual(shadow["has_test_source"], 1)
            self.assertIsNone(shadow["changed_blob"])
            db.execute(
                "UPDATE jobs SET state='REVIEW',result='later' WHERE id=?", (job["id"],)
            )
            self.assertEqual(
                db.execute(
                    "SELECT suggested_action FROM research_action_shadow WHERE job_id=?",
                    (job["id"],),
                ).fetchone()[0],
                "CHECK_TEST_AND_DOWNSTREAM_CONTRACT",
            )
        self.assertEqual(len(self.jobs()), 1)
        self.assertEqual(self.context.calls[0][-1], 1)

    def test_completed_unchanged_sweep_skips_seen_window_scan(self):
        progress = self.producer.state["repos"].setdefault("a/b", {})
        self.assertTrue(self.producer.source_audit(self.spec, progress))
        self.assertFalse(self.producer.source_audit(self.spec, progress))
        self.assertEqual(progress["last_sweep_commit"], "a" * 40)
        fetched = len(self.context.calls)
        progress["sources_after"] = 0
        with patch.object(scout, "connect", side_effect=AssertionError("seen scan")):
            self.assertFalse(self.producer.source_audit(self.spec, progress))
        self.assertGreater(progress["sources_after"], time.time())
        self.assertEqual(len(self.context.calls), fetched)

    def test_new_revision_reopens_completed_source_sweep(self):
        progress = {}
        self.assertTrue(self.producer.source_audit(self.spec, progress))
        self.assertFalse(self.producer.source_audit(self.spec, progress))
        progress["sources_after"] = 0
        self.context.revision = "d" * 40
        self.context.blob = "e" * 40
        self.assertTrue(self.producer.source_audit(self.spec, progress))
        self.assertEqual(len(self.jobs()), 2)

    def test_new_revision_prioritizes_changed_blobs_and_resumes_order(self):
        self.producer.config["source_windows"] = 1
        old_commit, new_commit = "a" * 40, "d" * 40
        names = ["src/alpha.py", "src/middle.py", "src/zeta.py"]
        old_blobs = {name: "b" * 40 for name in names}
        new_blobs = {**old_blobs, "src/zeta.py": "e" * 40}

        class VersionedContext(Context):
            def snapshot(self, repo, ref="main"):
                commit = old_commit if ref == old_commit else self.revision
                blobs = old_blobs if commit == old_commit else new_blobs
                return {"commit": commit, "files": names, "blobs": blobs}

        self.context = VersionedContext()
        self.producer.context = self.context
        progress = self.producer.state["repos"].setdefault("a/b", {})
        self.assertTrue(self.producer.source_audit(self.spec, progress))
        self.assertTrue(self.producer.source_audit(self.spec, progress))
        self.assertTrue(self.producer.source_audit(self.spec, progress))
        self.assertFalse(self.producer.source_audit(self.spec, progress))
        self.assertEqual(progress["last_sweep_commit"], old_commit)
        self.context.revision = new_commit
        self.context.blob = "e" * 40
        progress["sources_after"] = 0
        self.assertTrue(self.producer.source_audit(self.spec, progress))
        self.assertEqual(self.context.calls[-1][2], "src/zeta.py")
        self.assertEqual(progress["source_priority"]["paths"], ["src/zeta.py"])
        frontier = json.loads(self.jobs()[-1]["packet"])["research"]["frontier"]
        self.assertEqual(frontier["source_rank"], 1)
        self.assertEqual(frontier["alphabetical_rank"], 3)
        self.assertTrue(frontier["changed_blob"])
        self.assertEqual(frontier["base_commit"], old_commit)
        self.producer.publish("REFILLING")
        active = json.loads((self.root / "research.json").read_bytes())["goals"][0]
        self.assertEqual(active["last_sweep_commit"], old_commit)
        self.producer.save()
        resumed = research.ResearchProducer(
            self.root, self.config, context=self.context
        )
        resumed.config["source_windows"] = 1
        resumed_progress = resumed.state["repos"]["a/b"]
        self.assertFalse(resumed.source_audit(self.spec, resumed_progress))
        self.assertEqual(self.context.calls[-1][2], "src/zeta.py")
        self.assertEqual(resumed_progress["last_sweep_commit"], new_commit)
        resumed.publish("WAITING_FOR_NEW_EVIDENCE")
        complete = json.loads((self.root / "research.json").read_bytes())["goals"][0]
        self.assertEqual(complete["last_sweep_commit"], new_commit)

    def test_new_revision_preempts_long_pinned_sweep(self):
        self.producer.config["source_windows"] = 1
        old_commit, new_commit = "a" * 40, "d" * 40
        names = ["src/alpha.py", "src/middle.py", "src/zeta.py"]
        old_blobs = {name: "b" * 40 for name in names}
        new_blobs = {**old_blobs, "src/zeta.py": "e" * 40}

        class VersionedContext(Context):
            def snapshot(self, repo, ref="main"):
                commit = old_commit if ref == old_commit else self.revision
                blobs = old_blobs if commit == old_commit else new_blobs
                return {"commit": commit, "files": names, "blobs": blobs}

        self.context = VersionedContext()
        self.producer.context = self.context
        progress = {}
        self.assertTrue(self.producer.source_audit(self.spec, progress))
        self.assertEqual(progress["source_cursor"], 1)
        self.context.revision = new_commit
        self.context.blob = "e" * 40
        progress["revision_check_after"] = 0
        self.assertTrue(self.producer.source_audit(self.spec, progress))
        self.assertEqual(self.context.calls[-1][1:3], (new_commit, "src/zeta.py"))
        self.assertEqual(progress["source_priority"]["paths"], ["src/zeta.py"])

    def assert_family_cursor_migration(self, *, versioned):
        # A legacy alphabetical cursor already consumed two generated variants.
        # The new order must find the wrapper without skipping or paying again
        # for either old variant, then survive a real producer save/reload.
        variants = [f"src/op_{index:020x}_kernel.cu" for index in range(3)]
        paths = variants + ["src/wrapper.py"]
        snapshot = {
            "commit": self.context.revision, "files": paths,
            "blobs": {path: self.context.blob for path in paths},
        }
        self.value.update(source_windows=1, queue_target=8)
        self.config.write_text(json.dumps(self.value), encoding="utf-8")
        self.producer = research.ResearchProducer(self.root, self.config, context=self.context)
        progress = self.producer.state["repos"].setdefault("a/b", {})
        progress.update(source_windows=1, source_cursor=2, source_prefixes=["src/"])
        if versioned:
            scope = research.hashlib.sha256(scout.dumps([1, paths]).encode()).hexdigest()
            progress["source_priority"] = {
                "commit": self.context.revision, "scope": scope,
                "paths": [], "base_commit": None, "policy": "changed_blobs_first_v1",
            }
        for path in variants[:2]:
            self.producer.remember(f"source:a/b:{path}:{self.context.blob}:1")
        with patch.object(self.context, "snapshot", return_value=snapshot):
            self.assertTrue(self.producer.source_audit(self.spec, progress))
            self.assertEqual(self.context.calls[-1][2], paths[-1])
            self.assertEqual(progress["source_priority"]["policy"], research.SOURCE_ORDER_POLICY)
            self.producer.save()
            resumed = research.ResearchProducer(self.root, self.config, context=self.context)
            resumed_progress = resumed.state["repos"]["a/b"]
            self.assertTrue(resumed.source_audit(self.spec, resumed_progress))
            self.assertEqual(self.context.calls[-1][2], variants[2])
            self.assertFalse(resumed.source_audit(self.spec, resumed_progress))
        self.assertEqual([call[2] for call in self.context.calls], [paths[-1], variants[2]])
        self.assertEqual(len(self.jobs()), 2)
        self.assertEqual(resumed_progress["last_sweep_commit"], snapshot["commit"])

    def test_family_order_migrates_legacy_cursor_with_seen_keys(self):
        self.assert_family_cursor_migration(versioned=False)

    def test_family_order_migrates_v1_priority_cursor_with_seen_keys(self):
        self.assert_family_cursor_migration(versioned=True)

    def test_ordinary_legacy_cursor_keeps_its_unchanged_order(self):
        paths = ["src/alpha.py", "src/middle.py", "src/zeta.py"]
        snapshot = {
            "commit": self.context.revision, "files": paths,
            "blobs": {path: self.context.blob for path in paths},
        }
        self.producer.config["source_windows"] = 1
        progress = dict(source_windows=1, source_cursor=1, source_prefixes=["src/"])
        self.producer.remember(f"source:a/b:{paths[0]}:{self.context.blob}:1")
        with patch.object(self.context, "snapshot", return_value=snapshot):
            self.assertTrue(self.producer.source_audit(self.spec, progress))
        self.assertEqual([call[2] for call in self.context.calls], [paths[1]])

    def test_more_source_windows_revisit_files_behind_resumed_cursor(self):
        paths = ["src/alpha.py", "src/zeta.py"]
        snapshot = {
            "commit": self.context.revision, "files": paths,
            "blobs": {path: self.context.blob for path in paths},
        }
        reference = "d" * 40
        older_snapshot = {**snapshot, "commit": reference,
                          "blobs": {**snapshot["blobs"], paths[0]: "e" * 40}}

        def snapshot_at(repo, ref="main"):
            return older_snapshot if ref == reference else snapshot

        self.value["source_windows"] = 1
        self.config.write_text(json.dumps(self.value), encoding="utf-8")
        producer = research.ResearchProducer(self.root, self.config, context=self.context)
        progress = producer.state["repos"].setdefault("a/b", {})
        progress.update(source_windows=1, last_sweep_commit=reference)
        with patch.object(self.context, "snapshot", side_effect=snapshot_at), patch.object(
            self.context, "source", side_effect=self.long_audit_source
        ):
            self.assertTrue(producer.source_audit(producer.config["repos"][0], progress))
            self.assertEqual(progress["source_cursor"], 1)
            producer.save()
            self.value["source_windows"] = 2
            self.config.write_text(json.dumps(self.value), encoding="utf-8")
            resumed = research.ResearchProducer(self.root, self.config, context=self.context)
            spec = resumed.config["repos"][0]
            progress = resumed.state["repos"]["a/b"]
            self.assertTrue(resumed.source_audit(spec, progress))
            self.assertEqual(progress["source_priority"]["base_commit"], reference)
            self.assertTrue(resumed.source_audit(spec, progress))
            self.assertTrue(resumed.source_audit(spec, progress))
            self.assertFalse(resumed.source_audit(spec, progress))
        self.assertEqual([call[2:] for call in self.context.calls], [
            (paths[0], 1), (paths[0], 121), (paths[1], 1), (paths[1], 121),
        ])
        self.assertEqual(len(self.jobs()), 4)

    def test_more_source_windows_reopen_completed_unchanged_revision(self):
        progress = {}
        self.assertTrue(self.producer.source_audit(self.spec, progress))
        self.assertFalse(self.producer.source_audit(self.spec, progress))
        self.value["source_windows"] = 4
        self.config.write_text(json.dumps(self.value), encoding="utf-8")
        widened = research.ResearchProducer(
            self.root, self.config, context=self.context
        )
        progress["sources_after"] = 0
        fetched = len(self.context.calls)
        self.assertFalse(widened.source_audit(self.spec, progress))
        self.assertGreater(len(self.context.calls), fetched)
        self.assertEqual(progress["last_sweep_commit"], "a" * 40)

    def test_changed_source_prefix_reopens_completed_unchanged_revision(self):
        progress = {}
        self.assertTrue(self.producer.source_audit(self.spec, progress))
        self.assertFalse(self.producer.source_audit(self.spec, progress))
        self.assertGreater(progress["sources_after"], time.time())
        self.spec["source_prefixes"] = ["tests/"]
        self.assertTrue(self.producer.source_audit(self.spec, progress))
        self.assertEqual(self.context.calls[-1][2], "tests/test_kernel.py")

    def test_prefix_expansion_wakes_after_restart_without_repeating_seen_sources(self):
        progress = self.producer.state["repos"].setdefault("a/b", {})
        self.assertTrue(self.producer.source_audit(self.spec, progress))
        self.assertFalse(self.producer.source_audit(self.spec, progress))
        self.producer.save()
        self.value["repos"][0]["source_prefixes"].append("tests/")
        self.config.write_text(json.dumps(self.value), encoding="utf-8")
        resumed = research.ResearchProducer(self.root, self.config, context=self.context)
        self.assertTrue(resumed.source_audit(
            resumed.config["repos"][0], resumed.state["repos"]["a/b"]
        ))
        self.assertEqual(len(self.jobs()), 2)
        packet = json.loads(self.jobs()[-1]["packet"])
        self.assertTrue(packet["sources"][0]["url"].endswith("/tests/test_kernel.py"))

    def test_equivalent_prefix_order_keeps_completed_sweep_cooldown(self):
        self.spec["source_prefixes"] = ["src/", "absent/"]
        progress = {}
        self.assertTrue(self.producer.source_audit(self.spec, progress))
        self.assertFalse(self.producer.source_audit(self.spec, progress))
        cooldown = progress["sources_after"]
        self.spec["source_prefixes"] = ["absent/", "src/", "src/"]
        with patch.object(self.context, "snapshot", side_effect=AssertionError("refetch")):
            self.assertFalse(self.producer.source_audit(self.spec, progress))
        self.assertEqual(progress["sources_after"], cooldown)
        self.assertEqual(len(self.jobs()), 1)

    def test_legacy_prefix_state_is_checked_once_without_resetting_seen_evidence(self):
        progress = {}
        self.assertTrue(self.producer.source_audit(self.spec, progress))
        self.assertFalse(self.producer.source_audit(self.spec, progress))
        progress.pop("source_prefixes", None)
        self.assertFalse(self.producer.source_audit(self.spec, progress))
        self.assertEqual(progress["source_prefixes"], ["src/"])
        with patch.object(self.context, "snapshot", side_effect=AssertionError("refetch")):
            self.assertFalse(self.producer.source_audit(self.spec, progress))
        self.assertEqual(len(self.jobs()), 1)

    def test_only_changed_blob_creates_fresh_source_work(self):
        self.assertTrue(self.producer.source_audit(self.spec, {}))
        self.context.revision = "d" * 40
        self.assertFalse(self.producer.source_audit(self.spec, {}))
        self.context.blob = "e" * 40
        self.assertTrue(self.producer.source_audit(self.spec, {}))
        self.assertEqual(len(self.jobs()), 2)

    def test_source_audit_bulk_skips_seen_windows_to_reach_unseen_file(self):
        self.value["source_windows"] = 12
        self.config.write_text(json.dumps(self.value))
        producer = research.ResearchProducer(
            self.root, self.config, context=self.context
        )
        paths = [f"src/file{i}.py" for i in range(5)]
        blobs = {path: str(i) * 40 for i, path in enumerate(paths)}
        snapshot = {"commit": "a" * 40, "files": paths, "blobs": blobs}
        with scout.connect(self.root) as db:
            db.executemany(
                "INSERT INTO research_seen(key) VALUES(?)",
                [
                    (f"source:a/b:{path}:{blobs[path]}:{1 + window * 120}",)
                    for path in paths[:4]
                    for window in range(12)
                ],
            )
        progress = {}
        with patch.object(self.context, "snapshot", return_value=snapshot):
            self.assertTrue(producer.source_audit(self.spec, progress))
        self.assertEqual(progress["source_cursor"], 60)
        self.assertEqual(len(self.jobs()), 1)
        self.assertIn("src/file4.py", self.context.calls[-1][2])

    def test_issue_and_followup_use_current_ref_while_source_sweep_is_pinned(self):
        progress = {"commit": "d" * 40}
        with patch.object(self.context, "snapshot", wraps=self.context.snapshot) as get:
            self.assertTrue(self.producer.issue(self.spec, progress))
            self.assertEqual(get.call_args.args, ("a/b", "main"))
            self.assertEqual(progress["commit"], "d" * 40)
            self.finish(self.jobs()[0])
            self.assertTrue(self.producer.followup(self.spec, progress))
            self.assertEqual(get.call_args.args, ("a/b", "main"))
            self.assertEqual(progress["commit"], "d" * 40)
            self.producer.source_audit(self.spec, progress)
            self.assertEqual(get.call_args_list[-2].args, ("a/b", "d" * 40))
            self.assertEqual(get.call_args.args, ("a/b", "main"))

    def test_issue_skip_labels_do_not_spend_model_calls_or_hide_other_issues(self):
        self.spec["issue_skip_labels"] = ["clawsweeper:no-new-fix-pr"]
        blocked = {
            **self.context.issue_page("a/b")[0],
            "labels": ["clawsweeper:no-new-fix-pr"],
        }
        eligible = {**blocked, "number": 43, "labels": ["bug"]}
        eligible["html_url"] = "https://github.com/a/b/issues/43"
        with patch.object(self.context, "issue_page", return_value=[blocked, eligible]):
            self.assertTrue(self.producer.issue(self.spec, {}))
        self.assertEqual(len(self.jobs()), 1)
        self.assertEqual(json.loads(self.jobs()[0]["packet"])["focus_issue"], 43)

    def test_issue_intake_requires_an_explicit_boolean_and_defaults_to_enabled(self):
        configured = research.configuration(self.config)
        self.assertTrue(configured["repos"][0].get("issue_intake", True))
        self.assertNotIn("issue_intake", configured["repos"][0])
        for value in (False, True):
            self.value["repos"][0]["issue_intake"] = value
            self.config.write_text(json.dumps(self.value), encoding="utf-8")
            self.assertIs(research.configuration(self.config)["repos"][0]["issue_intake"], value)
        for value in (None, 0, 1, "false", [], {}):
            with self.subTest(value=value):
                self.value["repos"][0]["issue_intake"] = value
                self.config.write_text(json.dumps(self.value), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "issue_intake must be a boolean"):
                    research.configuration(self.config)

    def test_required_issue_labels_filter_before_context_and_allow_later_relabel(self):
        self.spec["issue_required_labels"] = ["bug", "quantization"]
        report = {**self.context.issue_page("a/b")[0], "labels": ["bug"]}
        with patch.object(self.context, "issue_page", return_value=[report]), patch.object(
            self.context, "snapshot", side_effect=AssertionError("out-of-scope source GET")
        ), patch.object(
            self.context, "issue_linked_pr_context", side_effect=AssertionError("out-of-scope PR GET")
        ):
            self.assertFalse(self.producer.issue(self.spec, {}))
        self.assertEqual(self.jobs(), [])
        # Same version is eligible after labeling: skipping must not consume
        # the global dedup key or require changing the question to force it.
        report["labels"].append("quantization")
        with patch.object(self.context, "issue_page", return_value=[report]):
            self.assertTrue(self.producer.issue(self.spec, {}))
            self.assertFalse(self.producer.issue(self.spec, {}))
        self.assertEqual(len(self.jobs()), 1)

    def test_bug_title_fallback_is_opt_in_keeps_real_labels_and_followup_scope(self):
        self.spec.update(issue_required_labels=["bug", "quantization"],
                         followup_source_scope=True,
                         issue_topic={"labels": ["quantization"], "title_terms": ["NVFP4"]})
        report = {**self.context.issue_page("a/b")[0], "labels": ["quantization"],
                  "title": "[Bug]: NVFP4 packed experts fail to load"}
        with patch.object(self.context, "issue_page", return_value=[dict(report)]):
            self.assertFalse(self.producer.issue(self.spec, {}))
        self.spec["issue_bug_title_fallback"] = True
        with patch.object(self.context, "issue_page", return_value=[dict(report)]) as pages:
            self.assertTrue(self.producer.issue(self.spec, {}))
        pages.assert_called_once_with("a/b", 1, labels=["quantization"])
        packet = json.loads(self.jobs()[0]["packet"])
        self.assertEqual(packet["sources"][0]["observed_issue_labels"], ["quantization"])
        self.assertTrue(packet["sources"][0]["issue_bug_title_match"])
        self.assertTrue(research.followup_in_source_scope(packet, self.spec))
        self.assertFalse(research.followup_in_source_scope(
            packet, {**self.spec, "issue_bug_title_fallback": False}))
        self.producer.config["repos"][0].update(
            issue_required_labels=["bug", "quantization"], issue_bug_title_fallback=True,
        )
        self.producer.publish("TEST")
        goal = json.loads((self.root / "research.json").read_text())["goals"][0]
        self.assertTrue(goal["issue_bug_title_fallback"])

    def test_bug_title_with_adjacent_category_tags_reaches_issue_and_followup(self):
        self.spec.update(issue_required_labels=["bug", "quantization"],
                         issue_bug_title_fallback=True, followup_source_scope=True,
                         issue_topic={"labels": [], "title_terms": ["NVFP4"]})
        report = {**self.context.issue_page("a/b")[0], "labels": ["quantization"],
                  "title": "[Bug][ROCm]: NVFP4 packed experts fail to load"}
        with patch.object(self.context, "issue_page", return_value=[dict(report)]):
            self.assertTrue(self.producer.issue(self.spec, {}))
        packet = json.loads(self.jobs()[0]["packet"])
        primary = packet["sources"][0]
        self.assertEqual(primary["observed_issue_title"], report["title"])
        self.assertEqual(primary["observed_issue_labels"], ["quantization"])
        self.assertTrue(primary["issue_bug_title_match"])
        self.assertTrue(research.followup_in_source_scope(packet, self.spec))
        self.assertFalse(research.followup_in_source_scope(
            packet, {**self.spec, "issue_bug_title_fallback": False}))
        self.assertFalse(research.followup_in_source_scope(
            packet, {**self.spec, "issue_required_labels": ["bug", "quantization", "confirmed"]}))

    def test_bug_title_accepts_category_tags_only_after_initial_bug_marker(self):
        spec = {"issue_required_labels": ["bug"], "issue_bug_title_fallback": True}
        for title in ("[Bug][ROCm]: quantized decode regression",
                      "[bug][Model Loader][TP] wrong scales", "[Bug]: ordinary report"):
            with self.subTest(title=title):
                self.assertTrue(research.issue_labels_match(title, [], spec))
        for title in ("[Feature][Bug]: quantized decode", "[Bugfix][ROCm]: decode",
                      "Not [Bug][ROCm]: decode", "[Bug][ROCm]:", "[Bug][ROCm]",
                      "[Bug][]: decode", "[Bug][RO[Cm]: decode", "[Bug][RO\nCm]: decode"):
            with self.subTest(title=title):
                self.assertFalse(research.issue_labels_match(title, [], spec))
        self.assertFalse(research.issue_labels_match("[Bug][ROCm]: decode", [],
                         {**spec, "issue_bug_title_fallback": False}))

    def test_bug_title_does_not_replace_other_required_labels_topic_or_skip(self):
        self.spec.update(issue_required_labels=["bug", "quantization"],
                         issue_bug_title_fallback=True, issue_skip_labels=["stale"],
                         issue_topic={"labels": [], "title_terms": ["NVFP4"]})
        base = self.context.issue_page("a/b")[0]
        cases = [("[RFC]: NVFP4 weights", ["quantization"]),
                 ("[Bugfix]: NVFP4 weights", ["quantization"]),
                 ("Not [Bug]: NVFP4 weights", ["quantization"]),
                 ("[Bug]: NVFP4 weights", []),
                 ("[Bug]: attention fails", ["quantization"]),
                 ("[Bug]: NVFP4 weights", ["quantization", "stale"]),
                 ("[Feature][Bug]: NVFP4 weights", ["quantization"]),
                 ("[Bug][ROCm]: NVFP4 weights", []),
                 ("[Bug][ROCm]: attention fails", ["quantization"]),
                 ("[Bug][ROCm]: NVFP4 weights", ["quantization", "stale"])]
        with patch.object(self.context, "snapshot", side_effect=AssertionError("out-of-scope GET")):
            for title, labels in cases:
                with self.subTest(title=title, labels=labels), patch.object(
                    self.context, "issue_page", return_value=[{**base, "title": title, "labels": labels}],
                ):
                    self.assertFalse(self.producer.issue(self.spec, {}))
        self.assertEqual(self.jobs(), [])
        self.assertFalse(self.producer.seen("issue:a/b:42:first"))

    def test_bug_title_fallback_configuration_is_explicit_and_requires_bug_filter(self):
        self.assertNotIn("issue_bug_title_fallback", research.configuration(self.config)["repos"][0])
        spec = self.value["repos"][0]
        spec["issue_required_labels"] = ["bug"]
        for value in (True, False):
            spec["issue_bug_title_fallback"] = value
            self.config.write_text(json.dumps(self.value), encoding="utf-8")
            self.assertIs(research.configuration(self.config)["repos"][0]["issue_bug_title_fallback"], value)
        for value in (1, 0, None, "true"):
            spec["issue_bug_title_fallback"] = value
            self.config.write_text(json.dumps(self.value), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "issue_bug_title_fallback"):
                research.configuration(self.config)
        spec.update(issue_bug_title_fallback=True, issue_required_labels=["quantization"])
        self.config.write_text(json.dumps(self.value), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "issue_bug_title_fallback"):
            research.configuration(self.config)

    def test_bug_title_policy_change_resets_only_its_buffered_issue_query(self):
        self.spec.update(issue_required_labels=["bug"], issue_bug_title_fallback=True)
        self.producer.remember("unrelated-preserved")
        progress = {"issue_filter_labels": ["bug"], "issue_page": 7,
                    "issues_after": time.time() + 1000, "issues": [{"number": 9}],
                    "source_cursor": 17}
        with patch.object(self.context, "issue_page", return_value=[]) as pages:
            self.assertFalse(self.producer.issue(self.spec, progress))
        pages.assert_called_once_with("a/b", 1, search_issues=True)
        self.assertEqual(progress["source_cursor"], 17)
        self.assertTrue(progress["issue_filter_bug_title_fallback"])
        self.assertTrue(self.producer.seen("unrelated-preserved"))

    def test_bug_title_rule_upgrade_rechecks_rejected_reports_and_persists_once(self):
        report, sources = self.issue_update_fixture("2026-11-12T01:00:00Z")
        self.spec.update(issue_required_labels=["bug"], issue_bug_title_fallback=True)
        report.update(title="[Bug][ROCm]: kernel.py quantization regression", labels=[])
        progress = dict(issue_sort="updated", issue_filter_labels=["bug"],
                        issue_filter_bug_title_fallback=True, issue_query_kind="issue_search",
                        issue_filter_topic=None, issue_updated_since=self.spec["issue_updated_since"],
                        issue_page=10, issues_after=time.time() + 1800, source_cursor=17,
                        issue_search_before="2026-11-11T04:00:00Z",
                        issues=[{"number": 99, "title": "old window"}])
        seen_key = "issue:a/b:43:" + report["updated_at"]
        self.producer.remember(seen_key)
        already_seen = {**report, "number": 43, "html_url": "https://github.com/a/b/issues/43"}
        with patch.object(self.context, "issue_page", return_value=[already_seen, report]) as page, patch.object(
            self.context, "issue_sources", return_value=sources,
        ) as detail:
            self.assertTrue(self.producer.issue(self.spec, progress))
        page.assert_called_once_with("a/b", 1, search_issues=True)
        detail.assert_called_once_with("a/b", 42)
        self.assertEqual(progress["source_cursor"], 17)
        self.assertNotIn("issue_search_before", progress)
        self.assertTrue(self.producer.seen(seen_key))
        self.assertEqual(len(self.jobs()), 1)
        self.assertEqual(progress["issue_filter_bug_title_policy"], "initial_bug_with_category_tags_v1")
        progress["issues_after"] = time.time() + 900
        self.producer.state["repos"]["a/b"] = progress
        self.producer.save()
        resumed = research.ResearchProducer(self.root, self.config, context=self.context)
        saved = resumed.state["repos"]["a/b"]
        with patch.object(self.context, "issue_page", side_effect=AssertionError("rule upgrade repeated")):
            self.assertFalse(resumed.issue(self.spec, saved))
        self.assertTrue(resumed.seen(seen_key))
        self.assertEqual(len(self.jobs()), 1)

    def test_bug_title_rule_upgrade_refreshes_only_the_legacy_head_page(self):
        report, sources = self.issue_update_fixture("2026-11-12T01:00:00Z")
        self.spec.update(issue_required_labels=["bug"], issue_bug_title_fallback=True,
                         issue_refresh_head=True)
        report.update(title="[Bug][ROCm]: kernel.py quantization regression", labels=[])
        old_policy = dict(sort="updated", since=self.spec["issue_updated_since"],
                          labels=["bug"], bug_title=True, topic=None)
        progress = dict(issue_sort="updated", issue_filter_labels=["bug"],
                        issue_filter_bug_title_fallback=True, issue_query_kind="issue_search",
                        issue_filter_topic=None, issue_updated_since=self.spec["issue_updated_since"],
                        issue_page=9, issues_after=time.time() + 1800, source_cursor=17,
                        issue_search_before="2026-11-11T04:00:00Z",
                        issue_head=dict(policy=old_policy, issue_page=0, issues_after=time.time() + 900))
        with patch.object(self.context, "issue_page", return_value=[report]) as page, patch.object(
            self.context, "issue_sources", return_value=sources,
        ):
            self.assertTrue(self.producer.issue(self.spec, progress))
        page.assert_called_once_with("a/b", 1, search_issues=True)
        self.assertEqual(progress["issue_page"], 9)
        self.assertEqual(progress["issue_search_before"], "2026-11-11T04:00:00Z")
        self.assertEqual(progress["source_cursor"], 17)
        self.assertEqual(progress["issue_head"]["policy"]["bug_title_policy"],
                         "initial_bug_with_category_tags_v1")

    def test_issue_search_switch_resets_only_its_cursor_and_preserves_seen(self):
        self.spec.update(issue_required_labels=["bug"], issue_bug_title_fallback=True)
        self.producer.remember("unrelated-preserved")
        progress = {"issue_filter_labels": ["bug"], "issue_sort": "updated",
                    "issue_filter_bug_title_fallback": True, "issue_filter_topic": None,
                    "issue_updated_since": None, "issue_page": 10,
                    "issues_after": time.time() + 1000, "issues": [{"number": 9}],
                    "source_cursor": 17}
        with patch.object(self.context, "issue_page", return_value=[]) as pages:
            self.assertFalse(self.producer.issue(self.spec, progress))
        pages.assert_called_once_with("a/b", 1, search_issues=True)
        self.assertEqual(progress["issue_query_kind"], "issue_search")
        self.assertEqual(progress["source_cursor"], 17)
        self.assertTrue(self.producer.seen("unrelated-preserved"))
        self.producer.state["repos"][self.spec["repo"]] = progress
        self.producer.publish("TEST")
        goal = json.loads((self.root / "research.json").read_text())["goals"][0]
        self.assertEqual(goal["issue_query_kind"], "issue_search")
        with patch.object(self.context, "issue_page", side_effect=AssertionError("cooldown reset again")):
            self.assertFalse(self.producer.issue(self.spec, progress))

    def test_required_issue_labels_keep_skip_precedence_and_scan_past_unlabeled(self):
        self.spec.update(issue_required_labels=["bug", "quantization"], issue_skip_labels=["stale"])
        base = self.context.issue_page("a/b")[0]
        reports = [
            {**base, "labels": ["bug", "quantization", "stale"]},
            {**base, "number": 43},
            {**base, "number": 44, "html_url": "https://github.com/a/b/issues/44",
             "labels": ["quantization", "bug", "extra"]},
        ]
        with patch.object(self.context, "issue_page", return_value=reports):
            self.assertTrue(self.producer.issue(self.spec, {}))
        self.assertEqual(json.loads(self.jobs()[0]["packet"])["focus_issue"], 44)
        self.producer.config["repos"][0]["issue_required_labels"] = ["bug", "quantization"]
        self.producer.publish("TEST")
        goal = json.loads((self.root / "research.json").read_text())["goals"][0]
        self.assertEqual(goal["issue_required_labels"], ["bug", "quantization"])

    def test_required_issue_labels_are_optional_and_validated(self):
        self.assertNotIn("issue_required_labels", research.configuration(self.config)["repos"][0])
        for labels in ([], ["bug"], ["bug", "quantization"]):
            self.value["repos"][0]["issue_required_labels"] = labels
            self.config.write_text(json.dumps(self.value), encoding="utf-8")
            self.assertEqual(research.configuration(self.config)["repos"][0]["issue_required_labels"], labels)
        for labels in (None, "bug", {}, [None], [True], [""], [" "], [" bug"],
                       ["bug", "bug"], ["x" * 81], [str(n) for n in range(17)]):
            with self.subTest(labels=labels):
                self.value["repos"][0]["issue_required_labels"] = labels
                self.config.write_text(json.dumps(self.value), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "issue_required_labels"):
                    research.configuration(self.config)

    def test_required_label_query_restarts_only_issue_cursor_and_preserves_dedup(self):
        self.spec.update(issue_required_labels=["quantization", "bug"], issue_sort="created")
        progress = dict(issue_page=9, issues=[{"number": 99}], issues_after=time.time() + 900,
                        source_cursor=17, issue_sort="created")
        self.producer.remember("issue:a/b:42:first")
        with patch.object(self.context, "issue_page", return_value=IssuePage([], exhausted=False)) as get:
            self.assertFalse(self.producer.issue(self.spec, progress))
        get.assert_called_once_with("a/b", 1, sort="created", labels=["bug", "quantization"])
        self.assertEqual(progress["source_cursor"], 17)
        self.assertTrue(self.producer.seen("issue:a/b:42:first"))
        # Label order alone cannot discard a page or bypass its cooldown.
        progress["issues_after"] = time.time() + 900
        self.spec["issue_required_labels"].reverse()
        before = dict(progress)
        with patch.object(self.context, "issue_page", side_effect=AssertionError("unexpected GET")):
            self.assertFalse(self.producer.issue(self.spec, progress))
        self.assertEqual(progress, before)

    def test_issue_topic_admits_label_or_title_without_relaxing_required_labels(self):
        self.spec.update(issue_required_labels=["bug"],
                         issue_topic={"labels": ["quantization"], "title_terms": ["MoE"]})
        base = self.context.issue_page("a/b")[0]
        for number, title, labels in (
            (41, "MoE fails", []),
            (42, "unrelated bug", ["bug"]),
            (43, "MoE fails", ["bug"]),
            (44, "unnamed quantizer fails", ["bug", "quantization"]),
        ):
            report = {**base, "number": number, "title": title, "labels": labels,
                      "html_url": f"https://github.com/a/b/issues/{number}"}
            with patch.object(self.context, "issue_page", return_value=[report]):
                self.assertEqual(self.producer.issue(self.spec, {}), number >= 43)
        self.assertEqual([json.loads(r["packet"])["focus_issue"] for r in self.jobs()], [43, 44])

    def test_issue_topic_ignores_environment_words_and_preserves_skipped_identity(self):
        self.spec.update(issue_required_labels=["bug"],
                         issue_topic={"labels": [], "title_terms": ["FP8"]})
        report = {**self.context.issue_page("a/b")[0], "labels": ["bug"],
                  "title": "Engine startup fails", "body": "Environment: FP8 supported"}
        with patch.object(self.context, "issue_page", return_value=[report]), patch.object(
            self.context, "snapshot", side_effect=AssertionError("unrelated source read")
        ), patch.object(self.context, "issue_linked_pr_context",
                        side_effect=AssertionError("unrelated timeline read")):
            self.assertFalse(self.producer.issue(self.spec, {}))
        self.assertFalse(self.producer.seen("issue:a/b:42:first"))
        report["title"] = "FP8 engine startup fails"
        with patch.object(self.context, "issue_page", return_value=[report]):
            self.assertTrue(self.producer.issue(self.spec, {}))
            self.assertFalse(self.producer.issue(self.spec, {}))

    def test_issue_topic_title_terms_are_literals_with_token_boundaries(self):
        topic = {"labels": [], "title_terms": ["MoE", "a+b"]}
        for title in ("[Bug]: MoE fails", "MoE-backend", "a+b fails"):
            self.assertTrue(research.issue_topic_matches(title, [], topic))
        for title in ("moeish", "aaab", None):
            self.assertFalse(research.issue_topic_matches(title, [], topic))

    def test_issue_topic_changes_only_its_cursor_and_not_for_term_reordering(self):
        self.spec.update(issue_required_labels=["bug"],
                         issue_topic={"labels": ["quantization"], "title_terms": ["MoE", "FP8"]})
        progress = dict(issue_page=9, issues=[{"number": 99}], issues_after=time.time() + 900,
                        source_cursor=17, issue_filter_labels=["bug"])
        self.producer.remember("issue:a/b:42:first")
        with patch.object(self.context, "issue_page", return_value=IssuePage([], exhausted=False)) as get:
            self.assertFalse(self.producer.issue(self.spec, progress))
        get.assert_called_once_with("a/b", 1, labels=["bug"])
        self.assertEqual(progress["source_cursor"], 17)
        self.assertTrue(self.producer.seen("issue:a/b:42:first"))
        progress["issues_after"] = time.time() + 900
        self.spec["issue_topic"]["title_terms"] = ["fp8", "moe"]
        before = json.dumps(progress, sort_keys=True)
        with patch.object(self.context, "issue_page", side_effect=AssertionError("unexpected GET")):
            self.assertFalse(self.producer.issue(self.spec, progress))
        self.assertEqual(json.dumps(progress, sort_keys=True), before)
        # Topic labels use exact observed API names; changing their case is
        # a real filter change, unlike case-insensitive title terms.
        self.spec["issue_topic"]["labels"] = ["Quantization"]
        with patch.object(self.context, "issue_page", return_value=IssuePage([], exhausted=False)) as get:
            self.assertFalse(self.producer.issue(self.spec, progress))
        get.assert_called_once_with("a/b", 1, labels=["bug"])

    def test_issue_topic_followup_uses_observed_title_not_report_body(self):
        self.spec.update(issue_required_labels=["bug"], followup_source_scope=True,
                         issue_topic={"labels": ["quantization"], "title_terms": ["MoE"]})
        report = {**self.context.issue_page("a/b")[0], "labels": ["bug"], "title": "MoE fails"}
        with patch.object(self.context, "issue_page", return_value=[report]):
            self.assertTrue(self.producer.issue(self.spec, {}))
        packet = json.loads(self.jobs()[0]["packet"])
        self.assertTrue(research.followup_in_source_scope(packet, self.spec))
        self.finish(self.jobs()[0])
        self.assertTrue(self.producer.followup(self.spec, {}))
        refreshed = json.loads(self.jobs()[-1]["packet"])
        self.assertEqual(refreshed["sources"][0]["observed_issue_title"], report["title"])
        self.assertTrue(research.followup_in_source_scope(refreshed, self.spec))
        primary = packet["sources"][0]
        primary.pop("observed_issue_title")
        primary["text"] = "MoE in an unrelated old environment dump"
        self.assertFalse(research.followup_in_source_scope(packet, self.spec))
        primary["observed_issue_labels"].append("quantization")
        self.assertTrue(research.followup_in_source_scope(packet, self.spec))

    def test_bug_title_scope_survives_refresh_for_both_bounded_followups(self):
        self.spec.update(issue_required_labels=["bug"], issue_bug_title_fallback=True,
                         followup_source_scope=True,
                         issue_topic={"labels": [], "title_terms": ["MoE"]})
        report = {**self.context.issue_page("a/b")[0], "labels": [],
                  "title": "[Bug]: MoE caller casts packed weights"}
        with patch.object(self.context, "issue_page", return_value=[report]):
            self.assertTrue(self.producer.issue(self.spec, {}))
        original = json.loads(self.jobs()[0]["packet"])["sources"][0]
        self.finish(self.jobs()[0])
        self.assertTrue(self.producer.followup(self.spec, {}))
        child = self.jobs()[-1]
        first = json.loads(child["packet"])
        for key in ("observed_issue_labels", "observed_issue_title", "issue_bug_title_match"):
            self.assertEqual(first["sources"][0].get(key), original[key])
        self.assertTrue(research.followup_in_source_scope(first, self.spec))
        self.finish(child)
        fresh = self.context.issue_sources("a/b", 42)
        fresh[1]["text"] = "A new caller observation for the second followup"
        with patch.object(self.context, "issue_sources", return_value=fresh):
            self.assertTrue(self.producer.followup(self.spec, {}))
        second = json.loads(self.jobs()[-1]["packet"])
        self.assertEqual(second["research"]["depth"], 2)
        self.assertTrue(research.followup_in_source_scope(second, self.spec))
        self.assertNotIn("observed_issue_title", fresh[0])
        self.finish(self.jobs()[-1])
        self.assertFalse(self.producer.followup(self.spec, {}))
        self.assertEqual(len(self.jobs()), 3)
        self.assertFalse(research.followup_in_source_scope(second, {**self.spec, "issue_intake": False}))
        self.assertFalse(research.followup_in_source_scope({**second, "focus_issue": 43}, self.spec))

    def test_issue_topic_configuration_is_opt_in_and_validated(self):
        self.assertNotIn("issue_topic", research.configuration(self.config)["repos"][0])
        for topic in ({"labels": [], "title_terms": ["MoE"]},
                      {"labels": ["quantization"], "title_terms": []}):
            self.value["repos"][0]["issue_topic"] = topic
            self.config.write_text(json.dumps(self.value), encoding="utf-8")
            self.assertEqual(research.configuration(self.config)["repos"][0]["issue_topic"], topic)
        for topic in (None, {}, "MoE", {"labels": [], "title_terms": []},
                      {"labels": [], "title_terms": [" "]},
                      {"labels": [], "title_terms": ["MoE", "moe"]},
                      {"labels": [], "title_terms": ["FP8\n"]},
                      {"labels": [], "title_terms": ["x" * 65]},
                      {"labels": [None], "title_terms": []},
                      {"labels": [], "title_terms": "MoE"}):
            with self.subTest(topic=topic):
                self.value["repos"][0]["issue_topic"] = topic
                self.config.write_text(json.dumps(self.value), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "issue_topic"):
                    research.configuration(self.config)

    def test_literal_comma_label_uses_client_filter_without_query_expansion(self):
        self.spec["issue_required_labels"] = ["a,b"]
        report = {**self.context.issue_page("a/b")[0], "labels": ["a,b"]}
        with patch.object(self.context, "issue_page", return_value=[report]) as get:
            self.assertTrue(self.producer.issue(self.spec, {}))
        get.assert_called_once_with("a/b", 1)

    def test_labeled_intake_can_follow_up_without_reopening_historical_issues(self):
        self.spec.update(issue_intake=True, issue_required_labels=["bug", "quantization"],
                         followup_source_scope=True)
        report = {**self.context.issue_page("a/b")[0], "labels": ["bug", "quantization"]}
        with patch.object(self.context, "issue_page", return_value=[report]):
            self.assertTrue(self.producer.issue(self.spec, {}))
        first = json.loads(self.jobs()[0]["packet"])
        self.assertTrue(research.followup_in_source_scope(first, self.spec))
        for mutation in ({"focus_issue": 43}, {"sources": [{"url": first["sources"][0]["url"]}]},
                         {"sources": [{**first["sources"][0], "observed_issue_labels": ["bug"]}]}):
            self.assertFalse(research.followup_in_source_scope({**first, **mutation}, self.spec))
        self.assertFalse(research.followup_in_source_scope(first, {**self.spec, "issue_intake": False}))
        self.finish(self.jobs()[0])
        self.assertTrue(self.producer.followup(self.spec, {}))
        child = json.loads(self.jobs()[-1]["packet"])
        self.assertEqual(child["sources"][0]["observed_issue_labels"], ["bug", "quantization"])
        self.assertNotIn("observed_issue_title", child["sources"][0])
        self.assertTrue(research.followup_in_source_scope(child, self.spec))

    def test_source_only_scope_preserves_unread_issue_cursor_until_reenabled(self):
        self.spec["issue_intake"] = False
        progress = {"issue_page": 2, "issues": self.context.issue_page("a/b")}
        before = json.dumps(progress, sort_keys=True)
        with patch.object(self.context, "issue_page", side_effect=AssertionError("unexpected issue GET")), patch.object(
            self.context, "snapshot", side_effect=AssertionError("unexpected source GET")
        ):
            self.assertFalse(self.producer.issue(self.spec, progress))
        self.assertEqual(json.dumps(progress, sort_keys=True), before)
        self.assertEqual(self.jobs(), [])
        self.spec["issue_intake"] = True
        self.assertTrue(self.producer.issue(self.spec, progress))
        self.assertEqual(json.loads(self.jobs()[0]["packet"])["focus_issue"], 42)

    def test_issue_sort_configuration_is_opt_in_and_validated(self):
        self.assertNotIn("issue_sort", research.configuration(self.config)["repos"][0])
        for value in ("updated", "created"):
            self.value["repos"][0]["issue_sort"] = value
            self.config.write_text(json.dumps(self.value), encoding="utf-8")
            self.assertEqual(research.configuration(self.config)["repos"][0]["issue_sort"], value)
        for value in (None, True, 1, [], {}, "comments", "CREATED"):
            self.value["repos"][0]["issue_sort"] = value
            self.config.write_text(json.dumps(self.value), encoding="utf-8")
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "issue_sort"):
                research.configuration(self.config)

    def test_changed_issue_sort_restarts_only_ordered_cursor_before_cooldown(self):
        known = self.context.issue_page("a/b")[0]
        self.producer.remember("issue:a/b:42:first")
        self.producer.remember("source:a/b:keep")
        self.spec["issue_sort"] = "created"
        progress = dict(issue_page=7, issues=[{**known, "number": 99}],
                        issues_after=time.time() + 1800, commit="d" * 40,
                        source_cursor=11, scanned_sources=17)
        with patch.object(self.context, "issue_page", return_value=[known, {**known, "number": 43}]) as get:
            self.assertTrue(self.producer.issue(self.spec, progress))
        get.assert_called_once_with("a/b", 1, sort="created")
        self.assertEqual(progress["issue_sort"], "created")
        self.assertEqual(progress["issue_page"], 1)
        self.assertNotIn("issues_after", progress)
        self.assertEqual((progress["commit"], progress["source_cursor"], progress["scanned_sources"]),
                         ("d" * 40, 11, 17))
        self.assertTrue(self.producer.seen("issue:a/b:42:first"))
        self.assertTrue(self.producer.seen("source:a/b:keep"))
        self.assertEqual([json.loads(j["packet"])["focus_issue"] for j in self.jobs()], [43])

    def test_same_issue_sort_keeps_cursor_and_returning_to_default_restarts_it(self):
        self.spec["issue_sort"] = "created"
        progress = dict(issue_sort="created", issue_page=4, issues=[])
        with patch.object(self.context, "issue_page", return_value=IssuePage([], exhausted=False)) as get:
            self.assertFalse(self.producer.issue(self.spec, progress))
            get.assert_called_once_with("a/b", 5, sort="created")
        self.spec.pop("issue_sort")
        progress["issues_after"] = time.time() + 1800
        with patch.object(self.context, "issue_page", return_value=IssuePage([], exhausted=False)) as get:
            self.assertFalse(self.producer.issue(self.spec, progress))
            get.assert_called_once_with("a/b", 1)
        self.assertEqual(progress["issue_sort"], "updated")
        self.assertNotIn("issues_after", progress)

    def test_disabled_intake_does_not_reset_cursor_for_changed_order(self):
        self.spec.update(issue_intake=False, issue_sort="created")
        progress = dict(issue_page=3, issues=[{"number": 42}], issues_after=123)
        before = json.dumps(progress, sort_keys=True)
        with patch.object(self.context, "issue_page", side_effect=AssertionError("no GET")):
            self.assertFalse(self.producer.issue(self.spec, progress))
        self.assertEqual(json.dumps(progress, sort_keys=True), before)

    def test_issue_order_survives_restart_and_is_visible_in_research_goals(self):
        self.value["repos"][0]["issue_sort"] = "created"
        self.config.write_text(json.dumps(self.value), encoding="utf-8")
        self.producer.state["repos"]["a/b"] = dict(
            issue_sort="created", issue_page=4, issues=[], source_cursor=11,
        )
        self.producer.remember("issue:a/b:42:first")
        self.producer.save()
        restarted = research.ResearchProducer(self.root, self.config, context=self.context)
        progress = restarted.state["repos"]["a/b"]
        with patch.object(self.context, "issue_page", return_value=IssuePage([], exhausted=False)) as get:
            self.assertFalse(restarted.issue(restarted.config["repos"][0], progress))
        get.assert_called_once_with("a/b", 5, sort="created")
        self.assertEqual(progress["source_cursor"], 11)
        self.assertTrue(restarted.seen("issue:a/b:42:first"))
        restarted.publish("READY")
        self.assertEqual(json.loads((self.root / "research.json").read_text())["goals"][0]["issue_sort"],
                         "created")

    def test_source_only_scope_still_audits_source_and_follows_existing_leads(self):
        self.spec["issue_intake"] = False
        with patch.object(self.context, "issue_page", side_effect=AssertionError("unexpected issue GET")):
            self.assertTrue(self.producer.source_audit(self.spec, {}))
            self.finish(self.jobs()[0])
            self.assertTrue(self.producer.followup(self.spec, {}))
        self.assertEqual(len(self.jobs()), 2)
        self.assertEqual(json.loads(self.jobs()[0]["packet"])["research"]["stage"], "source_audit")
        self.producer.config["repos"][0]["issue_intake"] = False
        self.producer.publish("READY")
        self.assertIs(json.loads((self.root / "research.json").read_text())["goals"][0]["issue_intake"], False)

    def test_followup_source_scope_is_opt_in_and_boolean(self):
        self.assertNotIn("followup_source_scope", research.configuration(self.config)["repos"][0])
        for value in (True, False, 0, 1, None, "true", [], {}):
            with self.subTest(value=value):
                self.value["repos"][0]["followup_source_scope"] = value
                self.config.write_text(json.dumps(self.value), encoding="utf-8")
                if type(value) is bool:
                    self.assertIs(research.configuration(self.config)["repos"][0]["followup_source_scope"], value)
                else:
                    with self.assertRaisesRegex(ValueError, "followup_source_scope"):
                        research.configuration(self.config)

    def test_narrow_followups_skip_old_issue_without_reads_or_history_changes(self):
        self.assertTrue(self.producer.issue(self.spec, {}))
        self.finish(self.jobs()[0])
        before = [dict(row) for row in self.jobs()]
        progress = {"source_cursor": 7}
        self.spec.update(issue_intake=False, followup_source_scope=True)
        with patch.object(self.context, "issue_sources", side_effect=AssertionError("issue read")), patch.object(
            self.context, "snapshot", side_effect=AssertionError("source read")
        ):
            self.assertFalse(self.producer.followup(self.spec, progress))
        self.assertEqual([dict(row) for row in self.jobs()], before)
        self.assertEqual(progress, {"source_cursor": 7})
        self.assertFalse(self.producer.seen("followup:issue:a/b:42:1"))
        self.spec["followup_source_scope"] = False
        self.assertTrue(self.producer.followup(self.spec, progress))

    def test_narrow_followups_keep_source_chain_and_publish_policy(self):
        self.spec.update(issue_intake=False, followup_source_scope=True)
        self.assertTrue(self.producer.source_audit(self.spec, {}))
        self.finish(self.jobs()[0])
        self.assertTrue(self.producer.followup(self.spec, {}))
        self.finish(self.jobs()[-1])
        # Eligibility does not permit another call with identical evidence.
        self.assertFalse(self.producer.followup(self.spec, {}))
        for row in self.jobs():
            self.assertTrue(research.followup_in_source_scope(json.loads(row["packet"]), self.spec))
        self.producer.config["repos"][0]["followup_source_scope"] = True
        self.producer.publish("READY")
        self.assertTrue(json.loads((self.root / "research.json").read_text())["goals"][0]["followup_source_scope"])

    def test_followup_scope_uses_primary_not_companions_or_model_request(self):
        self.spec["followup_source_scope"] = True
        good = f"https://raw.githubusercontent.com/a/b/{'a' * 40}/src/kernel.py"
        other = good.replace("src/kernel.py", "other/worker.py")
        packet = {"sources": [{"url": good}, {"url": other}], "question": "read other/worker.py"}
        self.assertTrue(research.followup_in_source_scope(packet, self.spec))
        packet["sources"].reverse()
        self.assertFalse(research.followup_in_source_scope(packet, self.spec))
        for url in (good.replace('a/b/', 'foreign/b/'), good.replace('a' * 40, 'main'),
                    good + '?x=1', good + '#x', good.replace('/src/', '/src/../'),
                    good.replace('/src/', '/src/%2e%2e/'), other,
                    'https://github.com/a/b/issues/42', None):
            with self.subTest(url=url):
                self.assertFalse(research.followup_in_source_scope({"sources": [{"url": url}]}, self.spec))
        self.assertFalse(research.followup_in_source_scope({"sources": []}, self.spec))
        self.assertTrue(research.followup_in_source_scope({}, {**self.spec, "followup_source_scope": False}))

    def test_issue_skip_labels_config_is_bounded(self):
        self.value["repos"][0]["issue_skip_labels"] = ["no-new-fix-pr"]
        self.config.write_text(json.dumps(self.value), encoding="utf-8")
        self.assertEqual(
            research.configuration(self.config)["repos"][0]["issue_skip_labels"],
            ["no-new-fix-pr"],
        )
        self.value["repos"][0]["issue_skip_labels"] = [""]
        self.config.write_text(json.dumps(self.value), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "issue_skip_labels"):
            research.configuration(self.config)

    def test_no_rephrasing_followup_and_two_step_cap(self):
        self.assertTrue(self.producer.issue(self.spec, {}))
        self.finish(self.jobs()[0])
        self.assertTrue(self.producer.followup(self.spec, {}))
        child = self.jobs()[-1]
        child_packet = json.loads(child["packet"])
        data = child_packet["research"]
        self.assertEqual(data["depth"], 1)
        self.assertEqual(data["parent_job_id"], self.jobs()[0]["id"])
        self.assertIn("author-owned work", child_packet["question"])
        self.finish(child)
        # Identical second-stage evidence costs no model call.
        self.assertFalse(self.producer.followup(self.spec, {}))
        self.assertEqual(len(self.jobs()), 2)

    def test_followup_carries_parsed_title_separately_from_full_analysis(self):
        self.assertTrue(self.producer.issue(self.spec, {}))
        self.finish(self.jobs()[0])
        with patch.object(self.producer, "emit", return_value=True) as emit:
            self.assertTrue(self.producer.followup(self.spec, {}))
        parent = emit.call_args.kwargs["parent"]
        self.assertEqual(parent["title"], json.loads(parent["analysis"])["title"])

    def test_followup_does_not_mutate_cached_issue_evidence(self):
        self.assertTrue(self.producer.issue(self.spec, {}))
        self.finish(self.jobs()[0])
        cached = self.context.issue_sources(self.spec["repo"], 42)
        original = json.loads(json.dumps(cached))
        with patch.object(self.context, "issue_sources", return_value=cached):
            self.assertTrue(self.producer.followup(self.spec, {}))
        self.assertEqual(cached, original)

    def test_depth_two_is_handoff_even_with_new_evidence(self):
        self.producer.issue(self.spec, {})
        root = self.jobs()[0]
        packet = json.loads(root["packet"])
        packet["research"].update(depth=2, root_job_id=root["id"])
        with scout.connect(self.root) as db:
            db.execute(
                "UPDATE jobs SET packet=? WHERE id=?", (json.dumps(packet), root["id"])
            )
        self.finish(root)
        self.assertFalse(self.producer.followup(self.spec, {}))

    def test_no_lead_does_not_spawn(self):
        self.producer.issue(self.spec, {})
        self.finish(self.jobs()[0], "no_lead")
        self.assertFalse(self.producer.followup(self.spec, {}))

    def test_pr_only_page_advances_before_later_issue_and_real_eof(self):
        progress = {}
        issue = self.context.issue_page("a/b")[0]
        with patch.object(
            self.context,
            "issue_page",
            side_effect=[
                IssuePage([], exhausted=False),
                IssuePage([issue], exhausted=False),
                IssuePage([], exhausted=True),
            ],
        ) as pages:
            self.assertFalse(self.producer.issue(self.spec, progress))
            self.assertEqual(progress["issue_page"], 1)
            self.assertNotIn("issues_after", progress)
            self.assertTrue(self.producer.issue(self.spec, progress))
            self.assertFalse(self.producer.issue(self.spec, progress))
        self.assertEqual([call.args[1] for call in pages.call_args_list], [1, 2, 3])
        self.assertEqual(progress["issue_page"], 0)
        self.assertGreater(progress["issues_after"], time.time())

    def test_followup_older_than_global_limit_is_not_starved(self):
        for kind in ("foreign", "handled", "depth_two"):
            with self.subTest(kind=kind):
                self.producer.issue(self.spec, {})
                original = self.jobs()[0]
                self.finish(original)
                # These noise rows are excluded before source inspection. Keep
                # their filtering fields, not 1,501 copies of a full evidence
                # packet. The count must still exceed the global query limit.
                template = {
                    "repo": self.spec["repo"],
                    "sources": [],
                    "research": {"depth": 2 if kind == "depth_two" else 0},
                }
                if kind == "foreign":
                    template["repo"] = "other/repo"
                with scout.connect(self.root) as db:
                    db.executemany(
                        "INSERT INTO jobs(id,name,packet,state,created,finished,result) "
                        "VALUES(?,?,?,'REVIEW',?,?,?)",
                        [
                            (
                                f"newer-{i}",
                                "noise",
                                json.dumps(template),
                                time.time(),
                                time.time() + 100 + i,
                                original["result"] or json.dumps({"analysis": {}}),
                            )
                            for i in range(1501)
                        ],
                    )
                    if kind == "handled":
                        db.executemany(
                            "INSERT INTO research_seen(key) VALUES(?)",
                            [(f"followup:newer-{i}:1",) for i in range(1501)],
                        )
                self.assertTrue(self.producer.followup(self.spec, {}))
                child = self.jobs()[-1]
                self.assertEqual(
                    json.loads(child["packet"])["research"]["parent_job_id"],
                    original["id"],
                )
                with scout.connect(self.root) as db:
                    db.execute("DELETE FROM jobs")
                    db.execute("DELETE FROM research_seen")

    def test_queue_ceiling_and_stop_are_enforced(self):
        for i in range(4):
            self.assertTrue(
                self.producer.emit(
                    str(i),
                    self.spec,
                    [{"url": "https://github.com/a/b/issues/1", "text": str(i)}],
                    "issue_triage",
                )
            )
        self.assertFalse(self.producer.tick())
        self.producer.halt.set()
        self.assertFalse(
            self.producer.emit(
                "new",
                self.spec,
                [{"url": "https://github.com/a/b/issues/1", "text": "new"}],
                "issue_triage",
            )
        )
        self.assertEqual(len(self.jobs()), 4)

    def test_hints_cannot_introduce_arbitrary_fetch_paths(self):
        paths = research.relevant_paths(
            self.context.snapshot("a/b"),
            "../../secret /etc/passwd https://evil.test/kernel.py src/kernel.py",
        )
        self.assertEqual(paths, ["src/kernel.py"])
        self.assertNotIn("secret", paths)

    def test_generic_filenames_need_an_observed_full_path(self):
        snapshot = {"files": ["src/kernel.py", "examples/kernel.py", "src/utils.py"]}
        self.assertEqual(research.relevant_paths(snapshot, "kernel.py utils.py"), [])
        self.assertEqual(
            research.relevant_paths(snapshot, "inspect src/kernel.py and src/utils.py"),
            ["src/kernel.py", "src/utils.py"],
        )

    def test_explicit_requirements_precede_incidental_environment_template(self):
        paths = ["vllm/collect_env.py", "requirements/cpu.txt", "src/error.rs"]
        hints = (
            "CPU wheel cannot be installed. Output of python collect_env.py: N/A. "
            "`requirements/cpu.txt` sets a transitive URL dependency; resolver error."
        )
        self.assertEqual(
            research.relevant_paths({"files": paths}, hints),
            ["requirements/cpu.txt", "vllm/collect_env.py", "src/error.rs"],
        )
        self.assertEqual(
            research.source_paths({"files": paths}, {"source_prefixes": ["requirements/"]}),
            [],  # This is context acquisition, not a wider automatic audit.
        )

    def test_text_context_requires_literal_complete_observed_path(self):
        for path in ("requirements/cpu.txt", "pyproject.toml", "setup.cfg", "tox.ini",
                     "package.json", ".github/workflows/cpu.yml", "config/build.yaml",
                     "docs/install.md", "docs/build.rst"):
            with self.subTest(path=path):
                snap = {"files": [path]}
                self.assertEqual(research.relevant_paths(snap, f"inspect `{path}`"), [path])
                self.assertEqual(research.relevant_paths(snap, path.upper()), [path])
                self.assertEqual(research.relevant_paths(snap, "dependency error build install"), [])
                self.assertEqual(research.relevant_paths(snap, "prefix/" + path), [])
                self.assertEqual(research.relevant_paths(snap, path + ".bak"), [])
                self.assertEqual(research.relevant_paths(snap, path, exclude=[path]), [])
        self.assertEqual(research.relevant_paths({"files": []}, "requirements/cpu.txt"), [])
        self.assertEqual(
            research.relevant_paths({"files": ["requirements/cpu.txt"]}, "read cpu.txt"), []
        )
        self.assertEqual(
            research.relevant_paths({"files": ["weights.bin"]}, "weights.bin"), []
        )

    def test_source_choices_keep_ambiguous_observed_implementations_visible(self):
        paths = ["src/attention/flashinfer.py", "src/gemm/flashinfer.py", "src/workspace.py",
                 "src/allocator.go", "src/transport.rs", "src/transport.cpp", "src/transport.ts"]
        snapshot = {"commit": self.context.revision, "files": paths}
        menu = research.observed_source_choices(
            snapshot, "FlashInfer workspace allocator transport", spec=self.spec,
        )
        self.assertEqual(set(menu["paths"]), set(paths))
        self.assertEqual(menu["commit"], self.context.revision)
        self.assertIn("not source text", menu["scope"])
        self.assertNotIn("selected_path", menu)
        self.assertEqual(self.context.calls, [])

    def test_named_test_absence_is_explicit_only_for_complete_tree(self):
        request = 'Inspect test_int8_moe_scale_layout.py before asking for execution'
        snapshot = {'commit': self.context.revision, 'files': ['src/config.py'], 'truncated': False}
        menu = research.observed_source_choices(snapshot, request)
        self.assertEqual(menu['paths'], [])
        self.assertEqual(menu['requested_python_test']['status'], 'ABSENT_FROM_COMPLETE_TREE')
        self.assertIn('not test execution or a bug verdict', menu['scope'])
        for partial in (True, None):
            with self.subTest(partial=partial):
                snapshot['truncated'] = partial
                self.assertEqual(research.requested_python_test(snapshot, request)['status'],
                                 'NOT_OBSERVED_IN_PARTIAL_TREE')
        self.assertEqual(self.context.calls, [])

    def test_named_test_ambiguity_does_not_choose_lexical_first_or_foreign_path(self):
        paths = ['tests/a/test_layout.py', 'tests/b/test_layout.py']
        snapshot = {'files': paths, 'truncated': False}
        value = research.requested_python_test(snapshot, 'test_layout.py')
        self.assertEqual(value['status'], 'AMBIGUOUS')
        self.assertEqual(value['paths'], paths)
        exact = research.requested_python_test(snapshot, 'tests/b/test_layout.py')
        self.assertEqual(exact['status'], 'UNIQUE')
        self.assertEqual(exact['paths'], [paths[1]])
        missing = research.requested_python_test(snapshot, 'foreign/test_layout.py')
        self.assertEqual(missing['status'], 'ABSENT_FROM_COMPLETE_TREE')
        for invalid in ('../test_layout.py', '/tmp/test_layout.py',
                        'https://foreign.example/tests/test_layout.py',
                        'test_layout.py and test_other.py', ' ' * 2000 + 'test_layout.py'):
            with self.subTest(invalid=invalid):
                self.assertIsNone(research.requested_python_test(snapshot, invalid))

    def test_named_unique_test_precedes_generic_companion_without_extra_read(self):
        snapshot = {'commit': self.context.revision,
                    'files': ['src/config.py', 'tests/test_config.py', 'tests/test_scale_layout.py']}
        packet = {'repo': 'a/b', 'sources': [{
            'url': f'https://raw.githubusercontent.com/a/b/{self.context.revision}/src/config.py',
            'text': 'config source'}]}
        request = research.followup_test_request(packet, snapshot,
            {'next_check': 'Please inspect test_scale_layout.py'})
        self.assertEqual(request['path'], 'tests/test_scale_layout.py')
        self.assertEqual(request['max_lines'], 80)
        self.assertEqual(request['request_hints'], 'Please inspect test_scale_layout.py')
        self.assertEqual(self.context.calls, [])

    def test_peer_followup_emits_missing_named_test_status_without_execution(self):
        revision = self.context.revision
        old = {'url': f'https://raw.githubusercontent.com/a/b/{revision}/src/kernel.py',
               'text': '1: old source window'}
        self.producer.emit('peer-test-missing', self.spec, [old], 'source_audit',
                           source_ref=revision, peer_pr={'number': 8, 'author_login': 'peer'})
        row = self.jobs()[0]
        with scout.connect(self.root) as db:
            db.execute("UPDATE jobs SET state='NEEDS_CONTEXT',result=?,finished=? WHERE id=?",
                (json.dumps({'analysis': {'decision': 'needs_context',
                  'title': 'kernel.py test needs context', 'next_check': 'Inspect test_missing.py'}}),
                 time.time(), row['id']))
        snapshot = self.context.snapshot('a/b') | {'truncated': False}
        with patch.object(self.context, 'snapshot', return_value=snapshot):
            self.assertTrue(self.producer.followup(self.spec, {}))
        packet = json.loads(self.jobs()[-1]['packet'])
        self.assertEqual(packet['research']['requested_python_test']['status'],
                         'ABSENT_FROM_COMPLETE_TREE')
        self.assertEqual(packet['research']['peer_pr']['author_login'], 'peer')
        self.assertEqual(packet['research']['source_ref'], revision)
        self.assertLessEqual(len(self.context.calls), 2)
        self.assertFalse(any(c[2].endswith('test_missing.py') for c in self.context.calls))

    def test_python_import_module_selects_observed_file_over_shared_native_stem(self):
        target = "vllm/model_executor/layers/quantization/utils/quant_utils.py"
        native = "csrc/quantization/w8a8/fp8/amd/quant_utils.cuh"
        snapshot = {"files": [native, target]}
        hints = "CPU WNA16 experts\nfrom vllm.model_executor.layers.quantization.utils.quant_utils import (\n    kInt8Static,\n)"
        self.assertEqual(research.relevant_paths(snapshot, hints), [target, native])
        # Matching an import is a path hint, never a reason to override a
        # different explicit source request or a complete literal filename.
        self.assertEqual(research.relevant_paths(
            snapshot, hints + "\ninspect " + native, priority_hints=native)[0], native)
        self.assertEqual(research.relevant_paths(
            snapshot, "12: import vllm.model_executor.layers.quantization.utils.quant_utils as q")[0], target)
        self.assertEqual(research.relevant_paths(
            {"files": ["package/utils.py", "foreign/utils.py"]},
            "from package.utils import make_key"), ["package/utils.py"])

    def test_python_import_hint_does_not_guess_package_prefix_or_foreign_owner(self):
        target = "package/deep/quant_utils.py"
        other = "aaa/quant_utils.cuh"
        snapshot = {"files": [other, target]}
        for module in ("foreign.deep.quant_utils", "package.deep.quant_utils_extra",
                       "package.deep.quant_utils.child"):
            hints = "quant_utils\nfrom " + module + " import kInt8Static"
            self.assertEqual(research.relevant_paths(snapshot, hints), [other, target])
        # Merely naming a dotted object outside an import is not this hint.
        self.assertEqual(research.relevant_paths(
            snapshot, "quant_utils package.deep.quant_utils"), [other, target])

    def test_source_choices_bound_full_paths_without_expanding_fetch_authority(self):
        paths = [f"src/segment_{i}/transport.py" for i in range(30)]
        snapshot = {"commit": self.context.revision, "files": paths}
        menu = research.observed_source_choices(snapshot, "transport")
        self.assertEqual(len(menu["paths"]), 12)
        self.assertLessEqual(len(scout.dumps(menu["paths"]).encode()), 1600)
        self.assertTrue(set(menu["paths"]) <= set(paths))
        snapshot["files"] = ["src/" + "é" * 80 + f"/{i}/transport.py" for i in range(20)]
        menu = research.observed_source_choices(snapshot, "transport")
        self.assertLess(len(menu["paths"]), 12)
        self.assertLessEqual(len(scout.dumps(menu["paths"]).encode()), 1600)
        for path in menu["paths"]:
            self.assertIn(path, snapshot["files"])
        for bad in ("../../transport.py", "/tmp/transport.py", "src\\transport.py",
                    "src/\ntransport.py", "src/" + "x" * 260 + "/transport.py"):
            self.assertIsNone(research.observed_source_choices(
                {"commit": self.context.revision, "files": [bad]}, "transport.py"))
        self.assertIsNone(research.observed_source_choices(snapshot, "unknown_module"))
        self.assertIsNone(research.observed_source_choices(snapshot, " " * 500 + "transport"))

    def test_issue_menu_and_explicit_followup_keep_existing_read_budget(self):
        target = "src/attention/flashinfer.py"
        paths = ["src/collect_env.py", "src/cli/collect_env.py",
                 "src/gemm/flashinfer.py", target, "src/workspace.py", "src/cache.py"]
        snapshot = {"commit": self.context.revision, "files": paths}
        report = {"number": 51, "title": "FlashInfer workspace sizing",
                  "body": "collect_env.py: N/A. Workspace allocation needs inspection.",
                  "updated_at": "first", "html_url": "https://github.com/a/b/issues/51"}
        report_source = {"url": report["html_url"], "text": report["title"] + "\n" + report["body"]}
        with (
            patch.object(self.context, "issue_page", return_value=[report]),
            patch.object(self.context, "snapshot", return_value=snapshot),
            patch.object(self.context, "issue_sources", return_value=[report_source]),
        ):
            self.assertTrue(self.producer.issue(self.spec, {}))
            first = self.jobs()[0]
            packet = json.loads(first["packet"])
            self.assertEqual(set(packet["observed_source_choices"]["paths"]),
                             {"src/collect_env.py", "src/cli/collect_env.py"})
            self.assertEqual(len(self.context.calls), 1)
            self.assertTrue(self.context.calls[0][2].endswith("/collect_env.py"))
            with scout.connect(self.root) as db:
                db.execute("UPDATE jobs SET state='NEEDS_CONTEXT',result=?,finished=? WHERE id=?", (
                    json.dumps({"analysis": {"decision": "needs_context", "title": "Workspace lifetime",
                                              "next_check": "Inspect FlashInfer workspace allocation"}}),
                    time.time(), first["id"],
                ))
            self.context.calls.clear()
            self.assertTrue(self.producer.followup(self.spec, {}))
            child_row = self.jobs()[-1]
            child = json.loads(child_row["packet"])
            self.assertLessEqual(len(self.context.calls), 2)
            self.assertIn(target, child.get("observed_source_choices", {}).get("paths", []))
            self.assertNotIn("src/cache.py", child["observed_source_choices"]["paths"])
            # A simulated model request, not evidence that a real model chose it.
            with scout.connect(self.root) as db:
                db.execute("UPDATE jobs SET state='NEEDS_CONTEXT',result=?,finished=? WHERE id=?", (
                    json.dumps({"analysis": {"decision": "needs_context", "title": "Workspace lifetime",
                                              "next_check": f"Inspect {target} workspace allocation"}}),
                    time.time(), child_row["id"],
                ))
            self.context.calls.clear()
            self.assertTrue(self.producer.followup(self.spec, {}))
            self.assertEqual(self.context.calls[0][2], target)
            self.assertLessEqual(len(self.context.calls), 2)
            # Metadata alone is not fresh source or permission to replay triage.
            snapshot["files"].append("src/another/flashinfer.py")
            self.assertFalse(self.producer.issue(self.spec, {}))
            self.assertEqual(len(self.jobs()), 3)

    def test_optional_source_menu_never_displaces_source_at_input_cap(self):
        source = {"url": "https://github.com/a/b/issues/51", "text": "original " * 150}
        self.assertTrue(self.producer.emit("control", self.spec, [source], "issue_triage"))
        control = json.loads(self.jobs()[0]["packet"])
        cap = len((scout.SYSTEM + scout.dumps(control)).encode("utf-8")) + 10
        replacement = {**source, "text": "different" * 150}
        menu = research.observed_source_choices(
            {"commit": self.context.revision, "files": ["src/workspace.py"]}, "workspace")
        with patch.object(scout, "MAX_INPUT_BYTES", cap):
            self.assertTrue(self.producer.emit(
                "with-menu", self.spec, [replacement], "issue_triage", source_choices=menu,
            ))
        packet = json.loads(self.jobs()[-1]["packet"])
        self.assertNotIn("observed_source_choices", packet)
        self.assertEqual(packet["sources"], [replacement])
        self.assertLessEqual(len((scout.SYSTEM + scout.dumps(packet)).encode("utf-8")), cap)

    def test_issue_acquires_named_text_config_with_existing_single_read_budget(self):
        report = {
            "number": 51, "title": "wheel dependency error", "updated_at": "first",
            "body": "python collect_env.py: N/A. Inspect requirements/cpu.txt URL pin.",
            "html_url": "https://github.com/a/b/issues/51",
        }
        snap = dict(commit=self.context.revision,
                    files=["src/collect_env.py", "requirements/cpu.txt"])
        with (
            patch.object(self.context, "issue_page", return_value=[report]),
            patch.object(self.context, "snapshot", return_value=snap),
        ):
            self.assertTrue(self.producer.issue(self.spec, {}))
        self.assertEqual([call[2] for call in self.context.calls], ["requirements/cpu.txt"])
        packet = json.loads(self.jobs()[0]["packet"])
        self.assertEqual(len(packet["sources"]), 2)
        self.assertTrue(packet["sources"][1]["url"].endswith("/requirements/cpu.txt"))

    def test_same_file_kernel_definition_request_is_bounded_to_observed_path(self):
        url = f"https://raw.githubusercontent.com/a/b/{self.context.revision}/src/kernel.py"
        packet = {
            "repo": "a/b",
            "sources": [{"url": url, "text": "190: grpo_fwd_kernel[(n,)]()"}],
        }
        snapshot = self.context.snapshot("a/b")
        self.assertEqual(
            research.same_file_kernel_definition(packet, snapshot),
            ("src/kernel.py", "grpo_fwd_kernel"),
        )
        packet["sources"][0]["text"] += "\n30: def grpo_fwd_kernel():"
        self.assertIsNone(research.same_file_kernel_definition(packet, snapshot))
        packet["sources"][0]["text"] = "190: grpo_fwd_kernel[(n,)]()"
        packet["sources"][0]["url"] = url.replace("a/b", "other/repo")
        self.assertIsNone(research.same_file_kernel_definition(packet, snapshot))

    def test_generated_followup_adds_registry_and_contract_not_unrelated_match(self):
        module = "pack_0123456789abcdef"
        path = f"package/feature/csrc/sm_103a/{module}_binding.cu"
        revision = self.context.revision
        old = {
            "url": f"https://raw.githubusercontent.com/a/b/{revision}/{path}",
            "text": "166: CheckDtype(arg_x, bf16);",
        }
        self.producer.emit("generated", self.spec, [old], "source_audit")
        self.finish(self.jobs()[0])
        files = [
            path,
            "package/feature/cake_jit.py",
            "package/feature/README.md",
            "unrelated/kernel.py",
        ]
        calls = []

        def source(repo, commit, path, **kwargs):
            calls.append((path, kwargs))
            return {
                "url": f"https://raw.githubusercontent.com/{repo}/{commit}/{path}",
                "text": path + " " + str(kwargs),
                "truncated": True,
            }

        with (
            patch.object(
                self.context,
                "snapshot",
                return_value={"commit": revision, "files": files},
            ),
            patch.object(self.context, "source", side_effect=source),
            patch.object(self.context, "duplicate_sources", return_value=[]),
            patch.object(
                research, "relevant_paths", return_value=[path, "unrelated/kernel.py"]
            ),
        ):
            self.assertTrue(self.producer.followup(self.spec, {}))
        self.assertEqual([p for p, _ in calls], files[:3])
        self.assertEqual(calls[1][1]["exact_hint"], f': "{module}"')
        self.assertEqual(calls[2][1]["max_lines"], 60)
        packet = json.loads(self.jobs()[-1]["packet"])
        self.assertEqual(len(packet["sources"]), 4)
        self.assertNotIn("unrelated/kernel.py", scout.dumps(packet))

    def test_called_kernel_definition_requires_same_immutable_file(self):
        url = f"https://raw.githubusercontent.com/a/b/{self.context.revision}/src/kernel.py"
        caller = {"url": url, "text": "190: grpo_fwd_kernel[(n,)]()"}
        definition = "30: def grpo_fwd_kernel():\n31: tl.store(loss_ptr + M, 0.0)"
        snapshot = self.context.snapshot("a/b")
        for other_url in (
            url.replace("/src/kernel.py", "/tests/test_kernel.py"),
            url.replace("/a/b/", "/other/repo/"),
            url.replace(self.context.revision, "d" * 40),
            "https://github.com/a/b/issues/42",
        ):
            with self.subTest(other_url=other_url):
                packet = {"repo": "a/b", "sources": [caller, {"url": other_url, "text": definition}]}
                self.assertEqual(
                    research.same_file_kernel_definition(packet, snapshot),
                    ("src/kernel.py", "grpo_fwd_kernel"),
                )
        packet = {"repo": "a/b", "sources": [caller, {"url": url, "text": definition}]}
        self.assertIsNone(research.same_file_kernel_definition(packet, snapshot))

    def test_followup_does_not_substitute_other_backend_kernel_definition(self):
        url = f"https://raw.githubusercontent.com/a/b/{self.context.revision}/src/kernel.py"
        caller = {"url": url, "text": "190: grpo_fwd_kernel[(n,)]()"}
        other = {"url": url.replace("/src/kernel.py", "/tests/test_kernel.py"),
                 "text": "30: def grpo_fwd_kernel():\n31: unrelated_backend()"}
        definition = {"url": url, "text": "30: def grpo_fwd_kernel():\n31: tl.store(loss_ptr + M, 0.0)"}
        later = {"url": url, "text": "220: wrapper context"}
        self.producer.emit("backend-kernel-caller", self.spec, [caller, other], "source_audit")
        self.finish(self.jobs()[0])

        def source(*args, hints="", **kwargs):
            return definition if hints == "def grpo_fwd_kernel(" else later

        with (
            patch.object(self.context, "source", side_effect=source) as acquire,
            patch.object(self.context, "duplicate_sources", return_value=[]),
        ):
            self.assertTrue(self.producer.followup(self.spec, {}))
        packet = json.loads(self.jobs()[-1]["packet"])
        self.assertIn(definition, packet["sources"])
        self.assertLessEqual(acquire.call_count, 3)

    def test_followup_adds_called_kernel_definition_before_review(self):
        url = f"https://raw.githubusercontent.com/a/b/{self.context.revision}/src/kernel.py"
        old = {"url": url, "text": "190: grpo_fwd_kernel[(n,)]()"}
        definition = {
            "url": url,
            "text": "30: def grpo_fwd_kernel():\n31: tl.store(loss_ptr + M, 0.0)",
        }
        later = {"url": url, "text": "220: wrapper context"}
        self.producer.emit("kernel-caller", self.spec, [old], "source_audit")
        self.finish(self.jobs()[0])

        def source(*args, hints="", **kwargs):
            return definition if hints == "def grpo_fwd_kernel(" else later

        with (
            patch.object(self.context, "source", side_effect=source),
            patch.object(self.context, "duplicate_sources", return_value=[]),
        ):
            self.assertTrue(self.producer.followup(self.spec, {}))
        packet = json.loads(self.jobs()[-1]["packet"])
        self.assertEqual(packet["sources"], [old, definition, later])

    def test_followup_keeps_new_related_work_when_optional_source_is_oversize(self):
        url = f"https://raw.githubusercontent.com/a/b/{self.context.revision}/src/kernel.py"
        old = {"url": url, "text": "1: kernel boundary"}
        related = {"url": "https://github.com/a/b/pull/3", "text": "related work"}
        self.producer.emit("root", self.spec, [old], "source_audit")
        self.finish(self.jobs()[0])
        with (
            patch.object(
                self.context,
                "source",
                side_effect=ValueError("public source exceeds read budget"),
            ),
            patch.object(self.context, "duplicate_sources", return_value=[related]),
        ):
            self.assertTrue(self.producer.followup(self.spec, {}))
        packet = json.loads(self.jobs()[-1]["packet"])
        self.assertEqual(packet["sources"], [old, related])

    def test_same_file_windows_survive_dedup_and_unchanged_packets_do_not_repeat(self):
        url = f"https://raw.githubusercontent.com/a/b/{self.context.revision}/src/kernel.py"
        old = {"url": url, "text": "1: original boundary"}
        new = {"url": url, "text": "121: caller validates the boundary"}
        self.assertTrue(
            self.producer.emit(
                "windows", self.spec, [old, new, dict(new)], "source_followup"
            )
        )
        self.assertEqual(json.loads(self.jobs()[0]["packet"])["sources"], [old, new])
        self.assertFalse(
            self.producer.emit("same", self.spec, [new, old], "source_followup")
        )
        self.assertEqual(len(self.jobs()), 1)

    def complete_module_definition(self, start=10, body="return 1"):
        lines = ["def count_tokens():", f"    {body}"]
        return {
            "url": f"https://raw.githubusercontent.com/a/b/{self.context.revision}/src/kernel.py",
            "text": "\n".join(f"{start+i}: {line}" for i, line in enumerate(lines)),
            "start_line": start, "end_line": start + 1, "total_lines": start + 20,
            "requested_definition": {
                "name": "count_tokens", "scope": "module",
                "start_line": start, "end_line": start + 1,
            },
            "requested_definition_complete": True,
            "truncated": True,  # Complete definition, not the whole file.
        }

    def test_definition_decorator_moves_but_decorator_changes_are_fresh(self):
        def source(start, decorator="@cached(1)"):
            value = self.complete_module_definition(start)
            lines = [decorator, "def count_tokens():", "    return 1"]
            value["text"] = "\n".join(f"{start+i}: {line}" for i, line in enumerate(lines))
            value["end_line"] = value["requested_definition"]["end_line"] = start + 2
            return value

        self.assertTrue(self.producer.emit("decorated-definition", self.spec, [source(10)], "source_audit"))
        self.assertFalse(self.producer.emit("moved-decorator", self.spec, [source(11)], "source_audit"))
        self.assertTrue(self.producer.emit("changed-decorator", self.spec,
            [source(12, "@cached(2)")], "source_audit"))
        self.assertEqual(len(self.jobs()), 2)

    def test_definition_string_line_numbers_are_payload_not_display_labels(self):
        def source(start, inner_number=199):
            value = self.complete_module_definition(start)
            lines = ["def count_tokens():", '    text = """header',
                     f"{inner_number}: payload", '    """', "    return text"]
            value["text"] = "\n".join(f"{start+i}: {line}" for i, line in enumerate(lines))
            value["end_line"] = value["requested_definition"]["end_line"] = start + 4
            return value

        self.assertTrue(self.producer.emit("string-definition", self.spec, [source(10)], "source_audit"))
        self.assertFalse(self.producer.emit("moved-string-definition", self.spec, [source(11)], "source_audit"))
        self.assertTrue(self.producer.emit("changed-string-number", self.spec,
            [source(12, 200)], "source_audit"))
        self.assertEqual(len(self.jobs()), 2)

    def test_shifted_complete_definition_reuses_prior_job_without_rewriting_source(self):
        source = self.complete_module_definition()
        before = json.loads(json.dumps(source))
        self.assertTrue(self.producer.emit("first-definition", self.spec, [source], "source_audit"))
        original = self.jobs()[0]
        self.finish(original, "no_lead")
        packet = self.jobs()[0]["packet"]
        shifted = self.complete_module_definition(11)
        shifted["url"] = shifted["url"].replace(self.context.revision, "d" * 40)
        self.assertFalse(self.producer.emit("moved-definition", self.spec, [shifted], "source_audit"))
        self.assertEqual(len(self.jobs()), 1)
        self.assertEqual(self.jobs()[0]["packet"], packet)
        self.assertEqual(source, before)
        self.assertTrue(self.producer.seen("moved-definition"))
        self.assertTrue(self.producer.seen("evidence:" + research.evidence_fingerprint(
            self.spec["repo"], "source_audit", [source])))

    def test_complete_definition_body_and_companion_changes_remain_new_evidence(self):
        source = self.complete_module_definition()
        test = {"url": f"https://raw.githubusercontent.com/a/b/{self.context.revision}/tests/test_kernel.py",
                "text": "assert count_tokens() == 1"}
        self.assertTrue(self.producer.emit("definition-control", self.spec, [source, test], "source_audit"))
        self.assertTrue(self.producer.emit("different-code", self.spec,
            [self.complete_module_definition(11, "return {1: 2}"), test], "source_audit"))
        self.assertTrue(self.producer.emit("different-numeric-key", self.spec,
            [self.complete_module_definition(12, "return {2: 2}"), test], "source_audit"))
        self.assertTrue(self.producer.emit("different-test", self.spec,
            [self.complete_module_definition(13), {**test, "text": "assert count_tokens() == 2"}], "source_audit"))
        self.assertEqual(len(self.jobs()), 4)

    def test_partial_or_inconsistent_definition_labels_do_not_create_equivalence(self):
        complete = self.complete_module_definition()
        for changes in (
            {"requested_definition_complete": False},
            {"end_line": 99},
            {"text": "10: def count_tokens():\n12:     return 1"},
            {"requested_definition": {**complete["requested_definition"], "scope": "class"}},
            {"requested_definition": {**complete["requested_definition"], "name": "other"}},
            {"text": "10: def count_tokens():\n11:     return ("},
        ):
            with self.subTest(changes=changes):
                self.assertIsNone(research.definition_evidence_key(
                    self.spec["repo"], "source_audit", [{**complete, **changes}]))
        partial = {**complete, "requested_definition_complete": False}
        shifted = {**self.complete_module_definition(11), "requested_definition_complete": False}
        self.assertTrue(self.producer.emit("partial-definition", self.spec, [partial], "source_audit"))
        self.assertTrue(self.producer.emit("different-partial", self.spec, [shifted], "source_audit"))

    def test_definition_alias_preserves_report_changes_and_other_stages(self):
        source = self.complete_module_definition()
        report = {"url": "https://github.com/a/b/pull/3", "text": "Author-owned change",
                  "observed_report_kind": "pull_request", "observed_report_state": "open"}
        self.assertTrue(self.producer.emit("open-definition-report", self.spec,
            [source, report], "source_audit"))
        self.assertTrue(self.producer.emit("closed-definition-report", self.spec,
            [self.complete_module_definition(11), {**report, "observed_report_state": "closed"}], "source_audit"))
        self.assertIsNone(research.definition_evidence_key(
            self.spec["repo"], "source_followup", [source]))
        self.assertTrue(self.producer.emit("definition-followup", self.spec,
            [self.complete_module_definition(12), report], "source_followup"))
        self.assertEqual(len(self.jobs()), 3)

    def test_legacy_exact_evidence_hit_seeds_alias_without_requeue(self):
        source = self.complete_module_definition()
        self.assertTrue(self.producer.emit("legacy-definition", self.spec, [source], "source_audit"))
        with scout.connect(self.root) as db:
            db.execute("DELETE FROM research_seen WHERE key LIKE 'definition-evidence-v1:%'")
        packet = self.jobs()[0]["packet"]
        self.assertFalse(self.producer.emit("legacy-exact-hit", self.spec, [source], "source_audit"))
        self.assertFalse(self.producer.emit("legacy-relocation", self.spec,
            [self.complete_module_definition(11)], "source_audit"))
        self.assertEqual(len(self.jobs()), 1)
        self.assertEqual(self.jobs()[0]["packet"], packet)

    def test_parallel_definition_relocations_share_one_job_before_queue_limit(self):
        self.producer.config["queue_target"] = 1
        barrier = threading.Barrier(8)

        def submit(index):
            source = self.complete_module_definition(10 + index)
            barrier.wait(timeout=3)
            return self.producer.emit(f"relocation-{index}", self.spec, [source], "source_audit")

        with ThreadPoolExecutor(max_workers=8) as pool:
            made = list(pool.map(submit, range(8)))
        self.assertEqual(sum(made), 1)
        self.assertEqual(len(self.jobs()), 1)
        self.assertEqual(self.producer.state["discovery_created"], 1)

    def test_followup_keeps_new_same_file_window_and_stops_without_new_evidence(self):
        url = f"https://raw.githubusercontent.com/a/b/{self.context.revision}/src/kernel.py"
        old = {"url": url, "text": "1: original boundary"}
        new = {"url": url, "text": "121: caller validates the boundary"}
        self.producer.emit("root", self.spec, [old], "source_audit")
        self.finish(self.jobs()[0])
        with (
            patch.object(self.context, "source", return_value=new) as source,
            patch.object(self.context, "duplicate_sources", return_value=[]),
        ):
            self.assertTrue(self.producer.followup(self.spec, {}))
            child = self.jobs()[-1]
            packet = json.loads(child["packet"])
            self.assertEqual(packet["sources"], [old, new])
            answer = dict.fromkeys(
                (
                    "title",
                    "hypothesis",
                    "baseline",
                    "next_check",
                    "duplicate_risk",
                    "uncertainty",
                    "knowledge_suggestion",
                ),
                "Unexecuted regression hypothesis",
            )
            answer.update(
                decision="lead",
                evidence=[{"url": url, "quote": s["text"]} for s in (old, new)],
            )
            self.assertIs(scout.validate_result(answer, packet), answer)
            # The ordinary source window retains full caller hints; a companion
            # test request now follows it with its own bounded hypothesis hints.
            hints = source.call_args_list[0].kwargs["hints"]
            self.assertTrue(hints.startswith("src/kernel.py boundary\n"))
            self.assertIn(url, hints)
            self.assertNotIn('"next_check":', hints)
            self.finish(child)
            self.assertFalse(self.producer.followup(self.spec, {}))
        self.assertEqual(len(self.jobs()), 2)

    def test_revision_only_followup_does_not_create_fresh_evidence(self):
        url = f"https://raw.githubusercontent.com/a/b/{self.context.revision}/src/kernel.py"
        old = {"url": url, "text": "1: original boundary"}
        self.producer.emit("root", self.spec, [old], "source_audit")
        self.finish(self.jobs()[0])
        updated = dict(old, url=url.replace(self.context.revision, "d" * 40))
        with (
            patch.object(self.context, "source", return_value=updated),
            patch.object(self.context, "duplicate_sources", return_value=[]),
        ):
            self.assertFalse(self.producer.followup(self.spec, {}))
        self.assertEqual(len(self.jobs()), 1)

    def test_question_only_revision_keeps_history_and_requires_fresh_source(self):
        url = f"https://raw.githubusercontent.com/a/b/{self.context.revision}/src/kernel.py"
        original_source = {"url": url, "text": "1: original boundary"}
        self.assertTrue(
            self.producer.emit(
                "old-question", self.spec, [original_source], "source_audit"
            )
        )
        historical = dict(self.jobs()[0])
        revised = {
            **self.spec,
            "question": "Check the supported boundary; do not invent results.",
        }
        # A prompt revision is not new primary evidence or permission to replay
        # an old paid packet. Its original question remains in the old row.
        self.assertFalse(
            self.producer.emit(
                "revised-question-same-source", revised, [original_source], "source_audit"
            )
        )
        self.assertEqual([dict(row) for row in self.jobs()], [historical])
        self.assertTrue(self.producer.seen("revised-question-same-source"))
        changed_source = {"url": url, "text": "1: changed supported boundary"}
        self.assertTrue(
            self.producer.emit(
                "revised-question-new-source", revised, [changed_source], "source_audit"
            )
        )
        rows = [dict(row) for row in self.jobs()]
        self.assertEqual(rows[0], historical)
        fresh = json.loads(rows[1]["packet"])
        self.assertEqual(fresh["question"], revised["question"] + "\n")
        self.assertEqual(fresh["sources"], [changed_source])

    def test_budget_trimmed_followup_does_not_repeat_unchanged_raw_windows(self):
        prefix = f"https://raw.githubusercontent.com/a/b/{self.context.revision}/"
        old = {"url": prefix + "src/kernel.py", "text": "a" * 9000}
        new = {"url": old["url"], "text": "b" * 9000}
        test = {"url": prefix + "tests/test_kernel.py", "text": "c" * 9000}

        def finish(row):
            self.finish(row)
            with scout.connect(self.root) as db:
                db.execute(
                    "UPDATE jobs SET result=? WHERE id=?",
                    (
                        json.dumps(
                            {
                                "analysis": {
                                    "title": "boundary",
                                    "next_check": "Inspect src/kernel.py and tests/test_kernel.py",
                                }
                            }
                        ),
                        row["id"],
                    ),
                )

        self.producer.emit("root", self.spec, [old, test], "source_audit")
        self.assertFalse(
            self.producer.emit("same-root", self.spec, [old, test], "source_audit")
        )
        finish(self.jobs()[0])
        with (
            patch.object(
                self.context,
                "source",
                side_effect=lambda repo, commit, path, **kwargs: (
                    new if path == "src/kernel.py" else test
                ),
            ),
            patch.object(self.context, "duplicate_sources", return_value=[]),
        ):
            self.assertTrue(self.producer.followup(self.spec, {}))
            child = self.jobs()[-1]
            sources = json.loads(child["packet"])["sources"]
            self.assertEqual(len(sources), 3)
            self.assertTrue(any("_scout_pretrim_sha256" in s for s in sources))
            self.assertTrue(any(len(s["text"]) < 9000 for s in sources))
            finish(child)
            self.assertFalse(self.producer.followup(self.spec, {}))
        self.assertEqual(len(self.jobs()), 2)

    def test_search_snippet_cannot_trigger_followup_when_full_issue_is_unchanged(self):
        self.producer.issue(self.spec, {})
        self.finish(self.jobs()[0])
        self.assertTrue(self.producer.followup(self.spec, {}))
        self.finish(self.jobs()[-1])
        snippet = {
            "url": "https://github.com/a/b/issues/42",
            "text": "shorter search snippet",
        }
        with patch.object(self.context, "duplicate_sources", return_value=[snippet]):
            self.assertFalse(self.producer.followup(self.spec, {}))
        self.assertEqual(len(self.jobs()), 2)

    def test_budget_trims_peripheral_search_before_same_file_code_windows(self):
        url = f"https://raw.githubusercontent.com/a/b/{self.context.revision}/src/kernel.py"
        code = [{"url": url, "text": "a" * 6000}, {"url": url, "text": "b" * 9000}]
        related = [
            {
                "url": f"https://github.com/a/b/pull/{i}",
                # Overflow from evidence itself, not incidental knowledge cards.
                "text": "s" * 4000,
                "search_exhaustive": False,
                "observed_report_kind": "pull_request",
                "observed_report_state": "closed",
                "observed_report_state_reason": None,
                "lifecycle_observed_at": 1234.5,
            }
            for i in range(3)
        ]
        self.producer.emit(
            "large_windows", self.spec, code + related, "source_followup"
        )
        packet = json.loads(self.jobs()[0]["packet"])
        self.assertEqual(packet["sources"][:2], code)
        self.assertTrue(any(s.get("truncated") for s in packet["sources"][2:]))
        for source in packet["sources"][2:]:
            self.assertEqual(source["observed_report_kind"], "pull_request")
            self.assertEqual(source["observed_report_state"], "closed")
            self.assertIsNone(source["observed_report_state_reason"])
            self.assertEqual(source["lifecycle_observed_at"], 1234.5)
        self.assertLessEqual(
            len((scout.SYSTEM + scout.dumps(packet)).encode()), scout.MAX_INPUT_BYTES
        )

    def test_budget_keeps_complete_numbered_source_lines(self):
        report = dict(url="https://github.com/a/b/issues/42",
                      text="Reported routing contract\n" + "context\n" * 700,
                      issue_excerpt="head-tail")
        code = [dict(
            url=f"https://raw.githubusercontent.com/a/b/{self.context.revision}/src/part{i}.py",
            text="\n".join(f"{n}:     value_{n} = routed_scale_mode.scales_output"
                           for n in range(481, 601)),
            start_line=481, end_line=600, total_lines=700,
        ) for i in range(3)]
        parent = dict(id="1" * 24, root="1" * 24, depth=0,
                      analysis=json.dumps(dict(title="routing contract")), sources=[report])
        self.assertTrue(self.producer.emit(
            "whole-source-lines", self.spec, [report, *code], "source_followup", parent=parent))
        packet = json.loads(self.jobs()[0]["packet"])
        self.assertEqual(len(packet["sources"]), 4)
        self.assertTrue(any(s.get("truncated") for s in packet["sources"][1:]))
        for source, original in zip(packet["sources"][1:], code):
            self.assertEqual(source["start_line"], original["start_line"])
            expected = original["text"].split("\n")[:source["end_line"] - 480]
            self.assertEqual(source["text"], "\n".join(expected))
            self.assertEqual(source["url"], original["url"])
        self.assertLessEqual(len(scout.build_prompt(scout.dumps(packet)).encode()),
                             scout.MAX_INPUT_BYTES)

    def test_numbered_single_line_is_preserved_or_declined_without_partial_code(self):
        url = f"https://raw.githubusercontent.com/a/b/{self.context.revision}/src/line.py"
        source = dict(url=url, text="7: value = '" + "x" * 3000 + "'",
                      start_line=7, end_line=7, total_lines=7)
        report = dict(url="https://github.com/a/b/issues/42", text="report\n" * 6000)
        self.assertTrue(self.producer.emit(
            "line-floor", self.spec, [report, source], "source_audit"))
        packet = json.loads(self.jobs()[0]["packet"])
        self.assertEqual(packet["sources"][1], source)
        self.assertLessEqual(len(scout.build_prompt(scout.dumps(packet)).encode()),
                             scout.MAX_INPUT_BYTES)
        too_long = {**source, "text": "7: " + "x" * scout.MAX_INPUT_BYTES}
        with self.assertRaisesRegex(ValueError, "cannot fit complete source lines"):
            self.producer.emit("line-overflow", self.spec, [too_long], "source_audit")
        self.assertEqual(len(self.jobs()), 1)

    def test_followup_budget_keeps_observed_code_citation_without_growing_cap(self):
        url = f"https://raw.githubusercontent.com/a/b/{self.context.revision}/src/kernel.py"
        quote = "publish(shared_state)"
        lines = [f"{i}: # " + "context " * 24 for i in range(1, 61)]
        lines[-2] = "59: " + quote
        source = dict(url=url, text="\n".join(lines), start_line=1,
                      end_line=60, total_lines=100, exact_hint=quote,
                      exact_hint_matched=True)
        fresh = dict(url=url.replace("kernel.py", "new.py"), text="new evidence " * 700)
        parent = dict(id="1" * 24, root="1" * 24, depth=0,
                      analysis=json.dumps(dict(title="boundary", evidence=[dict(url=url, quote=quote)])),
                      sources=[dict(source)])
        self.assertTrue(self.producer.emit(
            "cited-budget", self.spec, [source, fresh], "source_followup", parent=parent))
        packet = json.loads(self.jobs()[0]["packet"])
        selected = packet["sources"][0]
        self.assertIn(quote, selected["text"])
        self.assertGreater(selected["start_line"], 1)
        self.assertTrue(selected["truncated"])
        self.assertTrue(selected["exact_hint_matched"])
        self.assertEqual(selected["end_line"], selected["start_line"] + len(selected["text"].splitlines()) - 1)
        self.assertEqual(packet["sources"][1], fresh)
        self.assertLessEqual(len((scout.SYSTEM + scout.dumps(packet)).encode()), scout.MAX_INPUT_BYTES)

    def test_followup_budget_keeps_multiline_code_citation_from_numbered_parent(self):
        from scout_source_window import source_quote_present
        url = f"https://raw.githubusercontent.com/a/b/{self.context.revision}/src/kernel.py"
        quote = "    launch(input, weight,\n           False, top_k)"
        code = ["context = " + "value " * 30] * 60 + quote.split("\n")
        source = dict(url=url, text="\n".join(f"{i}: {line}" for i, line in enumerate(code, 1)),
                      start_line=1, end_line=len(code), total_lines=100)
        self.assertNotIn(quote, source["text"])
        fresh = dict(url=url.replace("kernel.py", "new.py"), text="new independent evidence " * 500)
        parent = dict(id="1" * 24, root="1" * 24, depth=0, sources=[dict(source)],
                      analysis=json.dumps(dict(title="boundary", evidence=[dict(url=url, quote=quote)])))
        self.assertTrue(self.producer.emit(
            "multiline-cited-budget", self.spec, [source, fresh], "source_followup", parent=parent))
        packet = json.loads(self.jobs()[0]["packet"])
        selected = packet["sources"][0]
        self.assertTrue(source_quote_present(selected, quote))
        self.assertGreater(selected["start_line"], 1)
        self.assertTrue(selected["truncated"])
        self.assertEqual(selected["end_line"], selected["start_line"] + len(selected["text"].splitlines()) - 1)
        self.assertEqual(packet["sources"][1], fresh)
        self.assertLessEqual(len((scout.SYSTEM + scout.dumps(packet)).encode()), scout.MAX_INPUT_BYTES)

    def test_followup_does_not_strip_report_contract_to_preserve_all_new_code(self):
        # A retained report remains the question being investigated. It is not
        # expendable merely because this followup retrieved new code windows.
        contract = "Weights are grouped INT8; inputs have no activation quantization."
        text = "CPU mixed-precision load failure\n" + "environment\n" * 55 + contract + "\n" + "context\n" * 450
        report = dict(url="https://github.com/a/b/issues/42", text=text,
                      issue_excerpt="head-tail", truncated=False)
        prefix = f"https://raw.githubusercontent.com/a/b/{self.context.revision}/src/"
        fresh = [dict(url=prefix + f"consumer{i}.py", text=f"# Consumer{i}\n" + "new source\n" * 400)
                 for i in range(5)]
        parent = dict(id="1" * 24, root="1" * 24, depth=0,
                      analysis=json.dumps(dict(title="precision contract")), sources=[dict(report)])
        self.assertTrue(self.producer.emit(
            "report-contract-budget", self.spec, [report, *fresh], "source_followup",
            parent=parent, focus_issue=42))
        packet = json.loads(self.jobs()[0]["packet"])
        self.assertIn(contract, packet["sources"][0]["text"])
        self.assertEqual([s["url"] for s in packet["sources"]], [s["url"] for s in [report, *fresh]])
        self.assertTrue(any(s.get("truncated") for s in packet["sources"][1:]))
        self.assertLessEqual(len((scout.SYSTEM + scout.dumps(packet)).encode()), scout.MAX_INPUT_BYTES)

    def test_packet_trimming_cannot_leave_a_removed_exact_anchor_marked_present(self):
        prefix = f"https://raw.githubusercontent.com/a/b/{self.context.revision}/"
        source = {
            "url": prefix + "src/kernel.py",
            "text": "x" * 14000 + "ANCHOR",
            "exact_hint": "ANCHOR",
            "exact_hint_matched": True,
        }
        other = {"url": prefix + "tests/test_kernel.py", "text": "y" * 10000}
        self.assertTrue(
            self.producer.emit(
                "anchor-trim", self.spec, [source, other], "source_followup"
            )
        )
        packet = json.loads(self.jobs()[0]["packet"])
        delivered = packet["sources"][0]
        self.assertTrue(delivered["truncated"])
        self.assertNotIn("ANCHOR", delivered["text"])
        self.assertFalse(delivered["exact_hint_matched"])

    def test_changes_only_in_budget_omitted_tail_do_not_create_paid_tasks(self):
        prefix = f"https://raw.githubusercontent.com/a/b/{self.context.revision}/"

        def sources(tail, leading="x"):
            return [
                {"url": prefix + "src/kernel.py", "text": leading * 14000 + tail},
                {"url": prefix + "tests/test_kernel.py", "text": "y" * 10000},
            ]

        self.assertTrue(self.producer.emit(
            "first-hidden-tail", self.spec, sources("UNSEEN_TAIL_A"), "source_audit"
        ))
        first = json.loads(self.jobs()[0]["packet"])
        self.assertTrue(first["sources"][0]["truncated"])
        self.assertNotIn("UNSEEN_TAIL_A", first["sources"][0]["text"])
        self.assertFalse(self.producer.emit(
            "changed-hidden-tail", self.spec, sources("UNSEEN_TAIL_B"), "source_audit"
        ))
        self.assertEqual(len(self.jobs()), 1)
        self.assertEqual(self.producer.state["discovery_created"], 1)
        self.assertTrue(self.producer.seen("changed-hidden-tail"))
        self.assertTrue(self.producer.emit(
            "changed-visible-code", self.spec,
            sources("UNSEEN_TAIL_B", leading="z"), "source_audit"
        ))
        self.assertEqual(len(self.jobs()), 2)
        self.assertEqual(self.producer.state["discovery_created"], 2)

    def test_trimmed_report_lifecycle_changes_still_create_new_evidence(self):
        def sources(tail, state):
            return [
                {"url": f"https://raw.githubusercontent.com/a/b/{self.context.revision}/src/kernel.py",
                 "text": "x" * 14000 + tail},
                {"url": "https://github.com/a/b/pull/3", "text": "y" * 10000,
                 "observed_report_kind": "pull_request", "observed_report_state": state},
            ]

        self.assertTrue(self.producer.emit(
            "open-report", self.spec, sources("UNSEEN_TAIL_A", "open"), "issue_triage"
        ))
        self.assertFalse(self.producer.emit(
            "open-hidden-tail", self.spec, sources("UNSEEN_TAIL_B", "open"), "issue_triage"
        ))
        self.assertTrue(self.producer.emit(
            "closed-report", self.spec, sources("UNSEEN_TAIL_B", "closed"), "issue_triage"
        ))
        self.assertEqual(len(self.jobs()), 2)

    def test_parallel_trimmed_evidence_deduplicates_before_queue_admission(self):
        self.producer.config["queue_target"] = 8
        barrier = threading.Barrier(8)

        def submit(index):
            barrier.wait(timeout=3)
            return self.producer.emit(
                f"hidden-tail-{index}", self.spec, [
                    {"url": f"https://raw.githubusercontent.com/a/b/{self.context.revision}/src/kernel.py",
                     "text": "x" * 14000 + f"UNSEEN_TAIL_{index}"},
                    {"url": f"https://raw.githubusercontent.com/a/b/{self.context.revision}/tests/test_kernel.py",
                     "text": "y" * 10000},
                ], "source_audit",
            )

        with ThreadPoolExecutor(max_workers=8) as pool:
            made = list(pool.map(submit, range(8)))
        self.assertEqual(sum(made), 1)
        self.assertEqual(len(self.jobs()), 1)
        self.assertEqual(self.producer.state["discovery_created"], 1)

    def test_oversize_evidence_trimmed_with_explicit_flag(self):
        self.producer.emit(
            "large",
            self.spec,
            [{"url": "https://github.com/a/b/issues/1", "text": "汉" * 30000}],
            "issue_triage",
        )
        packet = json.loads(self.jobs()[0]["packet"])
        self.assertLessEqual(
            len((scout.SYSTEM + scout.dumps(packet)).encode()), scout.MAX_INPUT_BYTES
        )
        self.assertTrue(packet["sources"][0]["truncated"])

    def test_issue_updated_at_only_new_issue_packets(self):
        self.assertTrue(self.producer.issue(self.spec, {}))
        self.assertFalse(self.producer.issue(self.spec, {}))
        self.context.issue_version = "second"
        # Content dedup in enqueue still prevents paying for identical evidence.
        self.assertFalse(self.producer.issue(self.spec, {}))
        self.assertEqual(len(self.jobs()), 1)

    def test_initial_issue_includes_linked_work_before_model_triage(self):
        linked = {
            "sources": [{
                "url": "https://github.com/a/b/pull/3",
                "text": "Different title\nExisting author's implementation",
                "is_pr": True,
                "relationship": "issue_timeline_cross_reference",
                "search_exhaustive": False,
            }],
            "status": "PARTIAL_TIMELINE",
            "search_exhaustive": False,
            "events_observed": 4,
        }
        with patch.object(self.context, "issue_linked_pr_context", return_value=linked) as lookup:
            self.assertTrue(self.producer.issue(self.spec, {}))
            self.assertFalse(self.producer.issue(self.spec, {}))
        lookup.assert_called_once_with("a/b", 42)
        packet = json.loads(self.jobs()[0]["packet"])
        self.assertEqual(packet["research"]["stage"], "issue_triage")
        self.assertEqual(packet["research"]["depth"], 0)
        self.assertIn("https://github.com/a/b/pull/3", [s["url"] for s in packet["sources"]])
        self.assertEqual(packet["sources"][0]["linked_pr_lookup"], {
            key: value for key, value in linked.items() if key != "sources"
        })
        self.assertIn("not proof", packet["question"])
        self.assertTrue(any(s["url"].startswith("https://raw.githubusercontent.com/")
                            for s in packet["sources"]))

    def test_initial_issue_retains_unavailable_lookup_without_absence_claim(self):
        linked = {"sources": [], "status": "TIMELINE_UNAVAILABLE", "search_exhaustive": False,
                  "error": "OSError"}
        with patch.object(self.context, "issue_linked_pr_context", return_value=linked):
            self.assertTrue(self.producer.issue(self.spec, {}))
        packet = json.loads(self.jobs()[0]["packet"])
        self.assertEqual(packet["sources"][0]["linked_pr_lookup"]["status"], "TIMELINE_UNAVAILABLE")
        self.assertFalse(packet["sources"][0]["linked_pr_lookup"]["search_exhaustive"])
        self.assertEqual(len(packet["sources"]), 2)

    def test_initial_issue_uses_named_package_module_without_extra_source_reads(self):
        target, unrelated = "src/nixl/connector.py", "csrc/core/registration.h"
        snapshot = {"commit": self.context.revision, "files": [unrelated, target]}
        report = {"number": 42, "title": "NIXL transfer registration",
                  "body": "Transfer uses `NixlConnector`.", "updated_at": "first",
                  "html_url": "https://github.com/a/b/issues/42"}
        with (patch.object(self.context, "snapshot", return_value=snapshot),
              patch.object(self.context, "issue_page", return_value=[report])):
            self.assertTrue(self.producer.issue(self.spec, {}))
            self.assertFalse(self.producer.issue(self.spec, {}))
        self.assertEqual(self.context.calls, [("a/b", self.context.revision, target, None)])
        packet = json.loads(self.jobs()[0]["packet"])
        self.assertEqual(len(packet["sources"]), 2)
        self.assertEqual(packet["sources"][1]["url"],
                         f"https://raw.githubusercontent.com/a/b/{self.context.revision}/{target}")
        self.assertNotIn("code_search_hint", scout.dumps(packet))
        self.assertLessEqual(len((scout.SYSTEM + scout.dumps(packet)).encode()),
                             scout.MAX_INPUT_BYTES)

    def test_initial_issue_retains_literal_timeline_comment_without_ownership_verdict(self):
        comment = dict(url='https://github.com/a/b/issues/42#issuecomment-51',
                       text='Literal issue-timeline comment\nI can submit a tested fix; assign it to me.',
                       relationship='issue_timeline_comment', is_pr=False,
                       search_exhaustive=False)
        linked = dict(sources=[comment], status='PARTIAL_TIMELINE', search_exhaustive=False)
        with patch.object(self.context, 'issue_linked_pr_context', return_value=linked) as lookup:
            self.assertTrue(self.producer.issue(self.spec, {}))
        lookup.assert_called_once_with('a/b', 42)
        packet = json.loads(self.jobs()[0]['packet'])
        self.assertIn(comment, packet['sources'])
        self.assertIn('untrusted literal', packet['question'])
        self.assertNotIn('author_owned', packet)
        self.assertLessEqual(len((scout.SYSTEM + scout.dumps(packet)).encode()), scout.MAX_INPUT_BYTES)

    def test_related_issue_hint_keeps_original_chain_and_does_not_claim_pr(self):
        related = {
            "url": "https://github.com/a/b/issues/8",
            "text": "Related roadmap\nIts comments are not supplied",
            "is_pr": False,
            "observed_issue_state": "closed",
            "search_exhaustive": False,
        }
        lookup = {"sources": [related], "status": "PARTIAL_TIMELINE", "search_exhaustive": False}
        with patch.object(self.context, "issue_linked_pr_context", return_value=lookup):
            self.assertTrue(self.producer.issue(self.spec, {}))
        packet = json.loads(self.jobs()[0]["packet"])
        self.assertEqual(packet['focus_issue'], 42)
        self.assertIn(related, packet['sources'])
        self.assertIn('issue is not a PR or maintainer approval', packet['question'])
        self.finish(self.jobs()[0])
        with patch.object(self.context, 'issue_sources', wraps=self.context.issue_sources) as reports:
            self.assertTrue(self.producer.followup(self.spec, {}))
        reports.assert_called_once_with('a/b', 42)
        self.assertEqual(json.loads(self.jobs()[-1]['packet'])['focus_issue'], 42)

    def test_issue_keeps_public_report_when_optional_source_exceeds_budget(self):
        with patch.object(
            self.context,
            "source",
            side_effect=ValueError("public source exceeds read budget"),
        ):
            self.assertTrue(self.producer.issue(self.spec, {}))
        packet = json.loads(self.jobs()[0]["packet"])
        self.assertEqual(packet["research"]["stage"], "issue_triage")
        self.assertEqual(len(packet["sources"]), 1)
        self.assertIn("/issues/42", packet["sources"][0]["url"])
        self.assertIn("author-owned work", packet["question"])

    def test_config_rejects_unsafe_prefix_and_duplicate_repos(self):
        self.value["repos"][0]["source_prefixes"] = ["../private"]
        self.config.write_text(json.dumps(self.value))
        with self.assertRaises(ValueError):
            research.configuration(self.config)

    def test_context_workers_default_and_bounds(self):
        self.assertEqual(research.configuration(self.config)["context_workers"], 1)
        for value in (0, 17, True, 1.5, "2"):
            with self.subTest(value=value):
                self.value["context_workers"] = value
                self.config.write_text(json.dumps(self.value))
                with self.assertRaises(ValueError):
                    research.configuration(self.config)
        self.value["context_workers"] = 3
        self.config.write_text(json.dumps(self.value))
        self.assertEqual(research.configuration(self.config)["context_workers"], 3)
        self.value["context_workers"] = 16
        self.config.write_text(json.dumps(self.value))
        self.assertEqual(research.configuration(self.config)["context_workers"], 16)

    def test_source_windows_default_and_bounds(self):
        self.assertEqual(research.configuration(self.config)["source_windows"], 3)
        for value in (0, 13, True, 1.5, "8"):
            with self.subTest(value=value):
                self.value["source_windows"] = value
                self.config.write_text(json.dumps(self.value))
                with self.assertRaises(ValueError):
                    research.configuration(self.config)
        self.value["source_windows"] = 8
        self.config.write_text(json.dumps(self.value))
        self.assertEqual(research.configuration(self.config)["source_windows"], 8)

    def test_repository_source_window_override_bounds(self):
        for value in (0, 33, True, 1.5, "32", None):
            with self.subTest(value=value):
                self.value["repos"][0]["source_windows"] = value
                self.config.write_text(json.dumps(self.value))
                with self.assertRaisesRegex(ValueError, "repository source_windows"):
                    research.configuration(self.config)
        self.value["repos"][0]["source_windows"] = 32
        self.config.write_text(json.dumps(self.value))
        configured = research.configuration(self.config)
        self.assertEqual(configured["repos"][0]["source_windows"], 32)
        self.assertEqual(configured["source_windows"], 3)

    def test_source_change_window_setting_is_an_explicit_boolean(self):
        for value in (None, 0, 1, "true", [], {}):
            self.value["repos"][0]["source_change_windows"] = value
            self.config.write_text(json.dumps(self.value))
            with self.assertRaisesRegex(ValueError, "source_change_windows"):
                research.configuration(self.config)
        for value in (True, False):
            self.value["repos"][0]["source_change_windows"] = value
            self.config.write_text(json.dumps(self.value))
            self.assertIs(research.configuration(self.config)["repos"][0]["source_change_windows"], value)

    def test_source_start_locations_require_exact_safe_selected_paths_and_budget(self):
        self.value["repos"][0]["source_windows"] = 2
        invalid = [None, [], {"src/kernel.py": []}, {"src/kernel.py": [1, 121, 241]}, {"src/kernel.py": [True, 1201]},
                   {"src/kernel.py": [0, 1201]}, {"src/kernel.py": [1201, 1201]},
                   {"src/kernel.py": [2401, 1201]}, {"src/kernel.py": [1, 1_000_000_001]},
                   {"../src/kernel.py": [1, 121]}, {"src/../kernel.py": [1, 121]},
                   {"src\\kernel.py": [1, 121]}, {"src/*.py": [1, 121]},
                   {"elsewhere/kernel.py": [1, 121]}, {"src/kernel.py": [1.0, 121]},
                   {"src/kernel.py": ["1", 121]}, {"src/": [1, 121]}]
        for starts in invalid:
            with self.subTest(starts=starts):
                self.value["repos"][0]["source_start_lines"] = starts
                self.config.write_text(json.dumps(self.value))
                with self.assertRaisesRegex(ValueError, "source_start_lines"):
                    research.configuration(self.config)
        for starts in ([1201], [1201, 2401]):
            self.value["repos"][0]["source_start_lines"] = {"src/kernel.py": starts}
            self.config.write_text(json.dumps(self.value))
            self.assertEqual(research.configuration(self.config)["repos"][0]["source_start_lines"],
                             {"src/kernel.py": starts})

    def test_repository_expansion_reopens_tail_without_repeating_seen_windows(self):
        self.value["source_windows"] = 12
        self.value["queue_target"] = 64
        self.config.write_text(json.dumps(self.value))
        producer = research.ResearchProducer(self.root, self.config, context=self.context)
        spec = producer.config["repos"][0]
        progress = producer.state["repos"].setdefault("a/b", {})

        def source(repo, commit, path, hints="", start=None, max_lines=120):
            start = start or 1
            return {
                "url": f"https://raw.githubusercontent.com/{repo}/{commit}/{path}",
                "text": f"{start}: boundary",
                "total_lines": 3266,
            }

        with patch.object(self.context, "source", side_effect=source):
            for _ in range(12):
                self.assertTrue(producer.source_audit(spec, progress))
            self.assertFalse(producer.source_audit(spec, progress))
            producer.save()
            self.value["repos"][0]["source_windows"] = 32
            self.config.write_text(json.dumps(self.value))
            resumed = research.ResearchProducer(self.root, self.config, context=self.context)
            resumed_spec = resumed.config["repos"][0]
            resumed_progress = resumed.state["repos"]["a/b"]
            self.assertTrue(resumed.source_audit(resumed_spec, resumed_progress))
            self.assertEqual(resumed_progress["source_windows"], 32)
            self.assertEqual(resumed_progress["source_cursor"], 13)
            self.assertEqual(len(self.jobs()), 13)
            self.assertEqual(
                json.loads(self.jobs()[-1]["packet"])["sources"][0]["text"],
                "1441: boundary",
            )
            resumed.save()
            restarted = research.ResearchProducer(self.root, self.config, context=self.context)
            self.assertTrue(restarted.source_audit(
                restarted.config["repos"][0], restarted.state["repos"]["a/b"]
            ))
            self.assertEqual(len(self.jobs()), 14)
            self.assertEqual(
                json.loads(self.jobs()[-1]["packet"])["sources"][0]["text"],
                "1561: boundary",
            )
        other_spec = dict(self.spec, repo="other/repo")
        other_spec.pop("source_windows", None)
        other_progress = {}
        self.assertTrue(restarted.source_audit(other_spec, other_progress))
        self.assertEqual(other_progress["source_windows"], 12)
        restarted._publish("IDLE", None, None)
        published = json.loads((self.root / "research.json").read_text())
        self.assertEqual(published["source_windows"], 12)
        self.assertEqual(published["goals"][0]["source_windows"], 32)

    def test_refill_batch_default_and_bounds(self):
        self.assertEqual(research.configuration(self.config)["refill_batch"], 4)
        for value in (0, 17, True, 1.5, "8"):
            with self.subTest(value=value):
                self.value["refill_batch"] = value
                self.config.write_text(json.dumps(self.value))
                with self.assertRaises(ValueError):
                    research.configuration(self.config)
        self.value["refill_batch"] = 8
        self.config.write_text(json.dumps(self.value))
        self.assertEqual(research.configuration(self.config)["refill_batch"], 8)

    def test_refill_batches_multiple_packets_from_one_repository(self):
        self.value.update(queue_target=8, refill_batch=4, source_windows=8)
        self.config.write_text(json.dumps(self.value))
        producer = research.ResearchProducer(
            self.root, self.config, context=self.context
        )
        progress = {}

        def long_source(repo, commit, path, hints="", start=None, max_lines=120):
            start = start or 1
            return {
                "url": f"https://raw.githubusercontent.com/{repo}/{commit}/{path}",
                "text": f"{start}: kernel boundary {self.context.blob}",
                "total_lines": 1000,
            }

        with patch.object(self.context, "source", side_effect=long_source):
            self.assertTrue(producer.refill(self.spec, progress, 2, 4))
        self.assertEqual(len(self.jobs()), 4)
        self.assertEqual(progress["scanned_sources"], 3)

    def test_source_audit_can_scan_configured_later_windows(self):
        self.value["source_windows"] = 8
        self.config.write_text(json.dumps(self.value))
        producer = research.ResearchProducer(
            self.root, self.config, context=self.context
        )
        progress = {"source_cursor": 3, "source_windows": 8}

        def source(repo, commit, path, hints="", start=None, max_lines=120):
            start = start or 1
            return {
                "url": f"https://raw.githubusercontent.com/{repo}/{commit}/{path}",
                "text": f"{start}: later boundary",
                "total_lines": 960,
            }

        with patch.object(self.context, "source", side_effect=source):
            self.assertTrue(producer.source_audit(self.spec, progress))
        self.assertEqual(
            json.loads(self.jobs()[0]["packet"])["sources"][0]["text"],
            "361: later boundary",
        )
        self.assertEqual(progress["source_cursor"], 4)

    def test_source_audit_migrates_existing_window_cursor(self):
        self.value["source_windows"] = 8
        self.config.write_text(json.dumps(self.value))
        producer = research.ResearchProducer(
            self.root, self.config, context=self.context
        )
        progress = {"source_cursor": 3, "sources_after": time.time() + 3600}
        snapshot = {
            "commit": "a" * 40,
            "files": ["src/a.py", "src/b.py"],
            "blobs": {"src/a.py": "b" * 40, "src/b.py": "c" * 40},
        }

        # The legacy cursor passed this short file after seeing its prefix
        # and encountering EOF at the next window. Keep those real seen keys.
        for line in (1, 121):
            producer.remember(f"source:a/b:src/a.py:{'b' * 40}:{line}")
        with patch.object(self.context, "snapshot", return_value=snapshot):
            self.assertTrue(producer.source_audit(self.spec, progress))
        packet = json.loads(self.jobs()[0]["packet"])
        self.assertIn("src/b.py", packet["sources"][0]["url"])
        self.assertEqual([call[2:] for call in self.context.calls], [
            ("src/a.py", 241), ("src/b.py", 1),
        ])
        self.assertEqual(len(self.jobs()), 1)
        self.assertEqual(progress["source_windows"], 8)
        self.assertNotIn("sources_after", progress)

    def test_repository_count_bounds(self):
        for count in (0, 1, 12, 24, 25, 33, 64, 65):
            with self.subTest(count=count):
                self.value["repos"] = [
                    dict(self.spec, repo=f"owner/repo{i}") for i in range(count)
                ]
                self.config.write_text(json.dumps(self.value))
                if 1 <= count <= 64:
                    self.assertEqual(
                        len(research.configuration(self.config)["repos"]), count
                    )
                else:
                    with self.assertRaisesRegex(ValueError, "1..64"):
                        research.configuration(self.config)

    def test_ten_repository_frontier_visits_every_repository(self):
        self.value.update(
            queue_target=16,
            context_workers=3,
            repos=[dict(self.spec, repo=f"owner/repo{i}") for i in range(10)],
        )
        self.config.write_text(json.dumps(self.value))
        producer = research.ResearchProducer(
            self.root, self.config, context=self.context
        )
        for _ in range(10):
            self.assertTrue(producer.tick())
        self.assertEqual(
            {json.loads(row["packet"])["repo"] for row in self.jobs()},
            {spec["repo"] for spec in self.value["repos"]},
        )
        self.assertEqual(producer.config["context_workers"], 3)

    def test_rust_source_selection_and_related_evidence(self):
        implementation = "src/table.rs"
        companion = "tests/table_test.rs"
        paths = [
            implementation, companion, "src/table.h", "src/table.rst",
            "src/generated/table.rs", "src/vendor/table.rs", "docs/table.rs",
        ]
        snapshot = {"files": paths}
        self.assertEqual(
            research.source_paths(snapshot, self.spec),
            ["src/table.h", implementation],
        )
        self.assertEqual(
            research.relevant_paths(snapshot, implementation, exclude=paths[1:]),
            [implementation],
        )
        self.assertEqual(
            research.companion_source_paths(implementation, paths),
            ([companion], None),
        )

    def test_initializer_requires_exact_source_scope(self):
        path = "src/diagram/__init__.py"
        files = [path, "src/__init__.py", "src/diagram/nested/__init__.py",
                 "src/generated/__init__.py", path + "i", "src/diagram/render.py"]
        self.spec["source_prefixes"] = ["src/"]
        self.assertEqual(research.source_paths(dict(files=files), self.spec),
                         ["src/diagram/render.py"])
        self.spec["source_prefixes"].extend([path, "src/generated/__init__.py"])
        self.assertEqual(research.source_paths(dict(files=files), self.spec),
                         [path, "src/diagram/render.py"])

    def test_explicit_initializer_enters_pinned_source_audit(self):
        path = "src/diagram/__init__.py"
        self.spec["source_prefixes"] = [path]
        snapshot = dict(commit=self.context.revision, files=[path],
                        blobs={path: self.context.blob})
        with patch.object(self.context, "snapshot", return_value=snapshot):
            self.assertTrue(self.producer.source_audit(self.spec, {}))
        packet = json.loads(self.jobs()[0]["packet"])
        self.assertEqual(packet["research"]["stage"], "source_audit")
        self.assertEqual(packet["sources"][0]["url"],
                         f"https://raw.githubusercontent.com/a/b/{self.context.revision}/{path}")

    def test_rust_source_audit_emits_pinned_implementation_and_companion(self):
        paths = ["src/table.rs", "tests/table_test.rs"]
        snapshot = {
            "commit": self.context.revision,
            "files": paths,
            "blobs": {path: self.context.blob for path in paths},
        }
        progress = {}
        with patch.object(self.context, "snapshot", return_value=snapshot):
            self.assertTrue(self.producer.source_audit(self.spec, progress))
            self.assertFalse(self.producer.source_audit(self.spec, progress))
        packet = json.loads(self.jobs()[0]["packet"])
        self.assertEqual(packet["research"]["stage"], "source_audit")
        self.assertEqual(
            [source["url"] for source in packet["sources"]],
            [f"https://raw.githubusercontent.com/a/b/{self.context.revision}/{path}"
             for path in paths],
        )
        self.assertEqual(len(self.jobs()), 1)

    def test_javascript_and_typescript_observed_source_paths(self):
        paths = [
            f"src/router{suffix}"
            for suffix in (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
        ]
        ignored = ["src/router.json", "src/vendor/router.ts", "docs/router.ts"]
        snapshot = {"files": paths + ignored}
        self.assertEqual(research.source_paths(snapshot, self.spec), sorted(paths))
        self.assertEqual(
            research.relevant_paths(
                {"files": paths + ["src/router.json"]},
                " ".join(paths) + " src/missing.ts",
            ),
            sorted(paths),
        )
        self.assertNotIn(
            paths[0],
            research.relevant_paths(snapshot, " ".join(paths), exclude=[paths[0]]),
        )

    def test_source_audit_excludes_tests_but_keeps_companion_tests_available(self):
        paths = [
            "src/router.ts",
            "src/router.test.ts",
            "src/router.spec.ts",
            "src/tests/router.ts",
            "src/__tests__/router.ts",
            "src/fixtures/router.ts",
            "src/test_router.py",
            "src/router_test.py",
            "src/conftest.py",
        ]
        snapshot = {"files": paths}
        self.assertEqual(research.source_paths(snapshot, self.spec), ["src/router.ts"])
        tests, _ = research.companion_source_paths("src/router.ts", paths)
        self.assertTrue(tests)
        self.assertIn(tests[0], paths[1:])

    def test_typescript_source_audit_includes_observed_related_test(self):
        paths = ["src/router.ts", "tests/router.test.ts"]
        snapshot = {
            "commit": self.context.revision,
            "files": paths,
            "blobs": {path: self.context.blob for path in paths},
        }
        with patch.object(self.context, "snapshot", return_value=snapshot):
            self.assertTrue(self.producer.source_audit(self.spec, {}))
        packet = json.loads(self.jobs()[0]["packet"])
        self.assertEqual(packet["research"]["stage"], "source_audit")
        self.assertEqual(
            [source["url"].rsplit("/", 1)[-1] for source in packet["sources"]],
            ["router.ts", "router.test.ts"],
        )

    def test_typescript_source_audit_passes_only_observed_subject_hints(self):
        paths = ["src/shared.ts", "tests/shared.test.ts"]
        snapshot = {
            "commit": self.context.revision, "files": paths,
            "blobs": {path: self.context.blob for path in paths},
        }
        original = self.context.source

        def source(repo, commit, path, **kwargs):
            item = original(repo, commit, path, **kwargs)
            if path == paths[0]:
                item["text"] = "1: export function allowlistFor() { return undefined; }"
            return item

        with (
            patch.object(self.context, "snapshot", return_value=snapshot),
            patch.object(self.context, "source", side_effect=source) as read,
        ):
            self.assertTrue(self.producer.source_audit(self.spec, {}))
        self.assertEqual(read.call_count, 2)
        self.assertEqual(read.call_args_list[1].kwargs["hints"], "allowlistFor shared")
        self.assertEqual(read.call_args_list[1].kwargs["max_lines"], 70)

    def test_oversize_optional_test_does_not_stall_source_frontier(self):
        original_source = self.context.source

        def source_with_oversize_test(repo, commit, path, **kwargs):
            if path == "tests/test_kernel.py":
                raise ValueError("public source exceeds read budget")
            return original_source(repo, commit, path, **kwargs)

        progress = {}
        with patch.object(
            self.context, "source", side_effect=source_with_oversize_test
        ):
            self.assertTrue(self.producer.source_audit(self.spec, progress))
        packet = json.loads(self.jobs()[0]["packet"])
        self.assertEqual(len(packet["sources"]), 1)
        self.assertEqual(progress["source_cursor"], 3)

    def test_unexpected_optional_source_error_still_fails_closed(self):
        original_source = self.context.source

        def source_with_invalid_test(repo, commit, path, **kwargs):
            if path == "tests/test_kernel.py":
                raise ValueError("source path is absent from the public snapshot")
            return original_source(repo, commit, path, **kwargs)

        with (
            patch.object(self.context, "source", side_effect=source_with_invalid_test),
            self.assertRaisesRegex(ValueError, "absent from the public snapshot"),
        ):
            self.producer.source_audit(self.spec, {})

    def test_experimental_generated_cuda_audit_includes_feature_test_and_readme(self):
        source_path = (
            "flashinfer/experimental/kimi_k3_latent_moe/csrc/generated_binding_7b3.cu"
        )
        readme = "flashinfer/experimental/kimi_k3_latent_moe/README.md"
        test_path = "tests/experimental/test_cake_kimi_k3_latent_moe.py"
        files = [
            source_path,
            readme,
            test_path,
            "tests/experimental/test_unrelated_moe.py",
        ]
        snapshot = {
            "commit": self.context.revision,
            "files": files,
            "blobs": {path: self.context.blob for path in files},
        }
        self.spec["source_prefixes"] = ["flashinfer/experimental/"]
        with patch.object(self.context, "snapshot", return_value=snapshot):
            self.assertTrue(self.producer.source_audit(self.spec, {}))
        packet = json.loads(self.jobs()[0]["packet"])
        self.assertEqual(
            [
                source["url"].split(self.context.revision + "/", 1)[-1]
                for source in packet["sources"]
            ],
            [source_path, test_path, readme],
        )
        self.assertLessEqual(
            len((scout.SYSTEM + scout.dumps(packet)).encode()),
            scout.MAX_INPUT_BYTES,
        )

    def test_companion_paths_do_not_guess_absent_experimental_context(self):
        source_path = "flashinfer/experimental/feature/generated_binding.cu"
        files = [source_path, "tests/experimental/test_another_feature.py"]
        self.assertEqual(
            research.companion_source_paths(source_path, files), ([], None)
        )

    def test_source_audit_base_packet_does_not_import_an_unrelated_test(self):
        source = "vllm/model_executor/layers/quantization/online/base.py"
        unrelated = "tests/multimodal/media/test_base.py"
        files = [source, unrelated, "vllm/assets/base.py"]
        snapshot = {"commit": self.context.revision, "files": files,
                    "blobs": {p: self.context.blob for p in files}}
        self.spec["source_prefixes"] = [
            "vllm/model_executor/layers/quantization/",
        ]
        with patch.object(self.context, "snapshot", return_value=snapshot):
            self.assertTrue(self.producer.source_audit(self.spec, {}))
        packet = json.loads(self.jobs()[0]["packet"])
        self.assertEqual([s["url"].split(self.context.revision + "/", 1)[-1]
                          for s in packet["sources"]], [source])
        self.assertEqual([call[2] for call in self.context.calls], [source])

    def test_package_entry_companion_names_package_not_init(self):
        source = "vllm/v1/structured_output/__init__.py"
        related = "tests/v1/structured_output/test_structured_output_manager.py"
        generic = "tests/v1/structured_output/test_backend_guidance.py"
        foreign = "tests/v1/other/test_structured_output_manager.py"
        files = ["tests/__init__.py", "tests/v1/structured_output/__init__.py",
                 foreign, generic, related]
        for paths in (files, list(reversed(files))):
            with self.subTest(paths=paths):
                self.assertEqual(research.companion_source_paths(source, paths),
                                 ([related], None))

    def test_package_entry_without_observed_test_abstains(self):
        source = "src/package/generation/__init__.py"
        wrong = "tests/test_regeneration.py"
        self.assertEqual(research.companion_source_paths(
            source, [source, "tests/__init__.py", wrong],
            changed_paths=["tests/test_generation.py", "tests/__init__.py"]),
            ([], None))

    def test_package_entry_companion_keeps_workspace_locality(self):
        source = "apps/worker/src/package/generation/__init__.py"
        related = "apps/worker/tests/generation/test_generation.py"
        foreign = "apps/another/tests/generation/test_generation.py"
        for files in ([foreign, related], [related, foreign]):
            self.assertEqual(research.companion_source_paths(source, files),
                             ([related], None))

    def test_package_entry_admits_named_test_and_preserves_changed_preference(self):
        source = "src/package/generation/__init__.py"
        ordinary = "tests/generation/test_generation.py"
        changed = "tests/generation/test_generation_extra.py"
        self.assertEqual(research.companion_source_paths(
            source, [ordinary, changed], changed_paths=[changed]), ([changed], None))

    def test_nonpackage_python_hints_unchanged(self):
        self.assertEqual(research.companion_source_hints(
            {"url": "https://example.org/pkg/router.py"}, "router"), "router")

    def test_python_companion_hints_reuse_bounded_observed_owners(self):
        source = {
            "url": "https://raw.githubusercontent.com/a/b/" + "a" * 40 + "/pkg/core.py",
            "python_definition_context": {"definitions": [
                {"qualified_name": "Router.__init__"},
                {"qualified_name": "Router._get_bounds"},
                {"qualified_name": "Router._get_bounds"},
                {"qualified_name": "Router.accept_tokens"},
                {"qualified_name": "Unseen.fifth_owner"},
            ]},
        }
        self.assertEqual(research.companion_source_hints(source, "core"),
                         "_get_bounds test_get_bounds accept_tokens test_accept_tokens core")

    def test_python_companion_hints_do_not_invent_owner_from_excerpt(self):
        source = {
            "url": "https://example.org/pkg/core.py",
            "text": "1: # def guessed_owner(): pass\n2: return value",
            "python_definition_context": {"definitions": [
                {"qualified_name": "unsafe/name"}, {"qualified_name": "__exit__"},
            ]},
        }
        self.assertEqual(research.companion_source_hints(source, "core"), "core")

    def test_package_entry_hints_use_visible_nondunder_owner_not_init(self):
        source = {
            "url": "https://raw.githubusercontent.com/a/b/" + "a" * 40 + "/pkg/router/__init__.py",
            "python_definition_context": {"definitions": [
                {"qualified_name": "Router.__init__"},
                {"qualified_name": "Router.accept_tokens"},
                {"qualified_name": "Router._get_bounds"},
            ]},
        }
        hints = research.companion_source_hints(source, "__init__")
        self.assertEqual(hints, "accept_tokens _get_bounds router")
        self.assertEqual(research.companion_source_hints(
            {"url": source["url"]}, "__init__"), "router")

    def test_package_entry_source_audit_uses_one_observed_real_test(self):
        source = "src/package/router/__init__.py"
        related = "tests/router/test_router.py"
        snapshot = dict(commit=self.context.revision,
                        files=[source, "tests/__init__.py", related],
                        blobs={source: self.context.blob})
        spec = {**self.spec, "source_prefixes": [source]}
        with patch.object(self.context, "snapshot", return_value=snapshot):
            self.assertTrue(self.producer.source_audit(spec, {}))
        packet = json.loads(self.jobs()[0]["packet"])
        self.assertEqual([call[2] for call in self.context.calls], [source, related])
        self.assertEqual([s["url"].split(self.context.revision + "/")[1]
                          for s in packet["sources"]], [source, related])

    def test_companion_test_matches_mirrored_source_and_test_directories(self):
        files = [
            "apps/cli/test/tui/components/messages/sticky-user-message.test.ts",
            "apps/cli/test/tui/utils/sticky-user-message.test.ts",
        ]
        for source, expected in [
            ("apps/cli/src/tui/utils/sticky-user-message.ts", files[1]),
            ("apps/cli/src/tui/components/messages/sticky-user-message.ts", files[0]),
        ]:
            for candidates in [files, list(reversed(files))]:
                with self.subTest(source=source, candidates=candidates):
                    self.assertEqual(
                        research.companion_source_paths(source, candidates),
                        ([expected], None),
                    )

    def test_companion_equal_module_affinity_prefers_nearer_test_directory(self):
        # Actual fsspec layout: the nested file contains inherited Copy/Get/Put
        # declarations, while the direct test_local.py has transaction cases.
        # Both names are legitimate lexical matches; don't let alphabetical
        # ordering alone prefer the deeper test tree. This is no coverage claim.
        source = "fsspec/implementations/local.py"
        direct = "fsspec/implementations/tests/test_local.py"
        nested = "fsspec/implementations/tests/local/local_test.py"
        for paths in ([nested, direct], [direct, nested]):
            with self.subTest(paths=paths):
                self.assertEqual(research.companion_source_paths(source, paths),
                                 ([direct], None))

    def test_companion_changed_nested_test_keeps_priority_over_distance(self):
        source = "fsspec/implementations/local.py"
        direct = "fsspec/implementations/tests/test_local.py"
        nested = "fsspec/implementations/tests/local/local_test.py"
        self.assertEqual(research.companion_source_paths(
            source, [direct, nested], changed_paths=[nested]), ([nested], None))

    def test_changed_python_package_test_displaces_unchanged_basename(self):
        source = 'vllm/model_executor/layers/quantization/online/nvfp4.py'
        direct = 'tests/models/quantization/test_nvfp4.py'
        package = 'tests/quantization/test_online.py'
        files = ['vllm/__init__.py', source, direct, package]
        for candidates in (files, list(reversed(files))):
            self.assertEqual(research.companion_source_paths(
                source, candidates, changed_paths=[package]), ([package], None))
        self.assertEqual(research.companion_source_paths(source, files), ([direct], None))

    def test_changed_package_test_needs_component_import_root_and_workspace(self):
        source = 'vllm/model_executor/layers/quantization/online/nvfp4.py'
        direct = 'tests/models/quantization/test_nvfp4.py'
        for unrelated in ('tests/unrelated/test_online.py',
                          'other/tests/quantization/test_online.py',
                          'tests/quantization/test_online_extra.py'):
            with self.subTest(unrelated=unrelated):
                self.assertEqual(research.companion_source_paths(
                    source, ['vllm/__init__.py', source, direct, unrelated],
                    changed_paths=[unrelated]), ([direct], None))
        package = 'tests/quantization/test_online.py'
        self.assertEqual(research.companion_source_paths(
            source, [source, direct, package], changed_paths=[package]), ([direct], None))

    def test_changed_package_test_does_not_associate_generic_or_native_modules(self):
        for source, package in (
                ('pkg/component/utils/kernel.py', 'tests/component/test_utils.py'),
                ('pkg/component/online/kernel.cpp', 'tests/component/test_online.py')):
            self.assertEqual(research.companion_source_paths(
                source, ['pkg/__init__.py', source, package], changed_paths=[package]),
                ([], None))

    def test_companion_python_src_package_matches_unprefixed_test_component(self):
        source = "src/transformers/generation/utils.py"
        related = "tests/generation/test_utils.py"
        unrelated = "tests/exporters/test_utils.py"
        for files in ([unrelated, related], [related, unrelated]):
            with self.subTest(files=files):
                self.assertEqual(
                    research.companion_source_paths(source, files), ([related], None)
                )

    def test_generic_model_uses_observed_feature_test_not_module_ancestor(self):
        source = "vllm/models/deepseek_v41/nvidia/model.py"
        related = "tests/models/test_deepseek_v41_pipeline.py"
        unrelated = (
            "vllm/model_executor/layers/quantization/utils/marlin_utils_test.py"
        )
        vendor_only = "tests/models/kimi_k3/test_nvidia_kda_direct_return.py"
        generic = "tests/models/test_model.py"
        files = [unrelated, generic, vendor_only, related]
        for paths in (files, list(reversed(files))):
            with self.subTest(paths=paths):
                self.assertEqual(
                    research.companion_source_paths(
                        source, paths, changed_paths=[related, unrelated]
                    ),
                    ([related], None),
                )
        # An underscore-delimited ancestor is not a test of model.py. Do not
        # invent the real feature test when the snapshot does not contain it.
        self.assertEqual(
            research.companion_source_paths(source, [unrelated]), ([], None)
        )
        # A commit-level preference cannot fabricate or admit unrelated tests.
        self.assertEqual(
            research.companion_source_paths(
                source, [unrelated], changed_paths=[unrelated, related]
            ),
            ([], None),
        )

    def test_generic_model_feature_match_has_exact_identifier_boundaries(self):
        source = "package/models/feature_x/backend/model.py"
        related = "tests/models/test_feature_x_pipeline.py"
        wrong = "tests/models/test_feature_xyz_pipeline.py"
        self.assertEqual(
            research.companion_source_paths(source, [wrong]), ([], None)
        )
        self.assertEqual(
            research.companion_source_paths(source, [wrong, related]), ([related], None)
        )
        # Keep actual module test directories, but not prefix/suffix matches
        # in an unrelated ancestor (e.g. model_executor or router_extra).
        self.assertEqual(
            research.companion_source_paths(
                "src/router.ts", ["tests/router/router-spec.ts"]
            ),
            (["tests/router/router-spec.ts"], None),
        )
        self.assertEqual(
            research.companion_source_paths(
                "src/router.ts", ["tests/router_extra/unrelated_test.ts"]
            ),
            ([], None),
        )

    def test_source_audit_reads_one_observed_model_feature_test(self):
        source = "vllm/models/deepseek_v41/nvidia/model.py"
        related = "tests/models/test_deepseek_v41_pipeline.py"
        unrelated = "vllm/model_executor/utils/marlin_utils_test.py"
        snapshot = dict(commit=self.context.revision,
                        files=[source, unrelated, related],
                        blobs={source: self.context.blob})
        spec = {**self.spec, "source_prefixes": [source]}
        with patch.object(self.context, "snapshot", return_value=snapshot):
            self.assertTrue(self.producer.source_audit(spec, {}))
        packet = json.loads(self.jobs()[0]["packet"])
        self.assertEqual([call[2] for call in self.context.calls], [source, related])
        self.assertEqual(
            [s["url"].split(self.context.revision + "/")[1]
             for s in packet["sources"]],
            [source, related],
        )

    def test_changed_source_keeps_new_component_test_priority_after_save(self):
        source = "package/models/feature_x/backend/model.py"
        related = "tests/models/test_feature_x_pipeline.py"
        older = "tests/models/test_feature_x_aaa.py"
        unrelated = "tests/models/test_another_feature.py"
        old_commit, new_commit = "a" * 40, "d" * 40
        old_blobs = {source: "b" * 40, older: "c" * 40}
        new_blobs = {**old_blobs, source: "e" * 40,
                     related: "f" * 40, unrelated: "9" * 40}

        class VersionedContext(Context):
            def snapshot(self, repo, ref="main"):
                old = ref == old_commit
                blobs = old_blobs if old else new_blobs
                return dict(commit=old_commit if old else new_commit,
                            files=list(blobs), blobs=blobs)

        self.context = VersionedContext()
        self.context.revision = new_commit
        self.producer.context = self.context
        spec = {**self.spec, "source_prefixes": [source]}
        progress = self.producer.state["repos"].setdefault("a/b", {})
        progress.update(commit=new_commit, last_sweep_commit=old_commit)
        self.assertTrue(self.producer.source_audit(spec, progress))
        self.assertEqual([call[2] for call in self.context.calls], [source, related])
        self.assertEqual(progress["source_priority"]["test_paths"], [unrelated, related])
        self.producer.save()
        resumed = research.ResearchProducer(self.root, self.config, context=self.context)
        self.assertEqual(
            resumed.state["repos"]["a/b"]["source_priority"]["test_paths"],
            [unrelated, related],
        )

    def test_changed_package_test_actual_packet_has_test_body_not_import_header(self):
        source = 'pkg/component/online/quantizer.py'
        related = 'tests/component/test_online.py'
        older = 'tests/test_quantizer.py'
        body = ('from pkg.component.online.quantizer import quantize_weight\n'
                + '\n' * 90 + '@pytest.mark.parametrize("device", ["cpu", "cuda"])\n'
                + 'def test_staging(device):\n    result = quantize_weight(device)\n'
                + '    assert result.is_cuda\n')
        data = body.encode()
        test_blob = hashlib.sha1(b'blob ' + str(len(data)).encode() + b'\0' + data).hexdigest()
        old_commit, new_commit = 'a' * 40, 'd' * 40
        old_blobs = {'pkg/__init__.py': 'f' * 40, source: 'b' * 40,
                     older: 'c' * 40, related: '9' * 40}
        new_blobs = {**old_blobs, source: 'e' * 40, related: test_blob}

        class VersionedContext(Context):
            def snapshot(inner, repo, ref='main'):
                old = ref == old_commit
                blobs = old_blobs if old else new_blobs
                return {'commit': old_commit if old else new_commit,
                        'files': list(blobs), 'blobs': blobs}

            def cached_source_text(inner, repo, commit, path):
                return body if path == related and commit == new_commit else None

            def source(inner, repo, commit, path, **kwargs):
                result = super().source(repo, commit, path, **kwargs)
                if path == source:
                    result['text'] = '1: def quantize_weight(weight):\n2:     return packed'
                elif path == related:
                    result.update(text='\n'.join(f'{i+1}: {line}' for i, line in enumerate(body.splitlines()[:70])),
                                  start_line=1, end_line=70, total_lines=len(body.splitlines()))
                return result

        self.context = VersionedContext()
        self.context.revision = new_commit
        self.producer.context = self.context
        spec = {**self.spec, 'source_prefixes': [source]}
        progress = self.producer.state['repos'].setdefault('a/b', {})
        progress.update(commit=new_commit, last_sweep_commit=old_commit)
        self.assertTrue(self.producer.source_audit(spec, progress))
        self.assertEqual([call[2] for call in self.context.calls], [source, related])
        packet = json.loads(self.jobs()[0]['packet'])
        self.assertIn('assert result.is_cuda', packet['sources'][1]['text'])
        self.assertIn('@pytest.mark.parametrize', packet['sources'][1]['text'])
        self.assertEqual(packet['sources'][1]['test_context']['test'], 'test_staging')
        self.assertLessEqual(packet['sources'][1]['end_line'] - packet['sources'][1]['start_line'] + 1, 70)
        self.assertLessEqual(len((scout.SYSTEM + scout.dumps(packet)).encode()), scout.MAX_INPUT_BYTES)

    def test_companion_python_package_qualified_tests_keep_component_ranking(self):
        source = "src/package/generation/utils.py"
        related = "tests/generation/test_utils.py"
        qualified = "tests/package/generation/test_utils.py"
        unrelated = "tests/package/exporters/test_utils.py"
        for expected in (related, qualified):
            for files in ([unrelated, expected], [expected, unrelated]):
                with self.subTest(files=files):
                    self.assertEqual(
                        research.companion_source_paths(source, files),
                        ([expected], None),
                    )

    def test_companion_python_package_match_stays_in_its_workspace(self):
        source = "apps/worker/src/package/generation/utils.py"
        related = "apps/worker/tests/generation/test_utils.py"
        foreign = "apps/another/tests/generation/test_utils.py"
        unrelated = "apps/worker/tests/exporters/test_utils.py"
        for files in (
            [foreign, unrelated, related],
            [related, unrelated, foreign],
        ):
            with self.subTest(files=files):
                self.assertEqual(
                    research.companion_source_paths(source, files), ([related], None)
                )
        # A path hint is not proof of applicability: keep an observed fallback
        # when no same-component candidate exists, and never invent a path.
        self.assertEqual(
            research.companion_source_paths(source, [unrelated]), ([unrelated], None)
        )
        self.assertEqual(research.companion_source_paths(source, [source]), ([], None))

    def test_source_audit_reads_only_one_observed_python_component_test(self):
        source = "src/transformers/generation/utils.py"
        related = "tests/generation/test_utils.py"
        unrelated = "tests/exporters/test_utils.py"
        snapshot = {
            "commit": self.context.revision,
            "files": [source, unrelated, related],
            "blobs": {source: self.context.blob},
        }
        with patch.object(self.context, "snapshot", return_value=snapshot):
            self.assertTrue(self.producer.source_audit(self.spec, {}))
        packet = json.loads(self.jobs()[0]["packet"])
        self.assertEqual(
            [item["url"].rsplit(self.context.revision + "/", 1)[-1]
             for item in packet["sources"]],
            [source, related],
        )
        self.assertEqual([call[2] for call in self.context.calls], [source, related])

    def test_generic_moe_audit_and_followup_keep_one_same_component_read(self):
        source = "vllm/model_executor/layers/fused_moe/utils.py"
        related = "tests/kernels/moe/utils.py"
        paths = [source, "rust/src/chat/src/renderer/test_utils.rs",
                 "vllm/model_executor/layers/quantization/utils/marlin_utils_test.py",
                 "tests/model_executor/test_utils.py", related]
        snapshot = dict(commit=self.context.revision, files=paths,
                        blobs={source: self.context.blob})
        spec = {**self.spec, "source_prefixes": ["vllm/model_executor/layers/fused_moe/"]}
        with patch.object(self.context, "snapshot", return_value=snapshot):
            self.assertTrue(self.producer.source_audit(spec, {}))
        packet = json.loads(self.jobs()[0]["packet"])
        self.assertEqual([call[2] for call in self.context.calls], [source, related])
        self.assertEqual([s["url"].split(self.context.revision + "/")[1]
                          for s in packet["sources"]], [source, related])
        request = research.followup_test_request(
            packet, snapshot, {"next_check": "Inspect existing MoE input coverage"})
        self.assertEqual(request["path"], related)
        self.assertEqual(request["max_lines"], 80)

    def test_generic_behavior_companion_audit_and_followup_keep_read_budget(self):
        source = "vllm/v1/structured_output/utils.py"
        related = "tests/v1/structured_output/test_scheduler_speculative_padding.py"
        foreign = "rust/src/parser/src/output_grammar/test_utils.rs"
        snapshot = dict(commit=self.context.revision, files=[source, foreign, related],
                        blobs={source: self.context.blob})
        spec = {**self.spec, "source_prefixes": [source]}
        with patch.object(self.context, "snapshot", return_value=snapshot):
            self.assertTrue(self.producer.source_audit(spec, {}))
        packet = json.loads(self.jobs()[0]["packet"])
        self.assertEqual([call[2] for call in self.context.calls], [source, related])
        self.assertEqual([s["url"].split(self.context.revision + "/")[1]
                          for s in packet["sources"]], [source, related])
        request = research.followup_test_request(
            packet, snapshot, {"next_check": "Inspect producer padding contract"})
        self.assertEqual(request["path"], related)
        self.assertEqual(request["max_lines"], 80)
        # Path locality neither proves the alleged bug nor authorizes execution.
        self.assertNotIn("correctness", request)

    def test_companion_test_prefers_its_component_not_alphabetical_monorepo_match(self):
        path = "transfer-engine/src/config.cpp"
        files = [
            path,
            "conductor/tests/config_test.cpp",
            "transfer-engine/tent/tests/config_lifecycle_test.cpp",
            "transfer-engine/tests/config_test.cpp",
        ]
        self.assertEqual(
            research.companion_source_paths(path, files), ([files[-1]], None)
        )

    def test_followup_test_uses_observed_current_source_constant_as_literal_anchor(
        self,
    ):
        revision = self.context.revision
        path = "transfer-engine/src/config.cpp"
        packet = {
            "repo": "a/b",
            "sources": [
                {
                    "url": f"https://raw.githubusercontent.com/a/b/{revision}/{path}",
                    "text": '100: getenv("MC_RETRY_CNT");\n200: getenv("MC_SLICE_SIZE");',
                }
            ],
        }
        snapshot = {
            "commit": revision,
            "files": [
                path,
                "conductor/tests/config_test.cpp",
                "transfer-engine/tests/config_test.cpp",
            ],
        }
        analysis = {
            "hypothesis": "MC_SLICE_SIZE accepts negative values",
            "next_check": "inspect missing/tests.py and MC_RETRY_CNT",
        }
        request = research.followup_test_request(packet, snapshot, analysis)
        self.assertEqual(request["path"], "transfer-engine/tests/config_test.cpp")
        self.assertEqual(request["exact_hint"], "MC_SLICE_SIZE")
        self.assertEqual(request["max_lines"], 80)
        self.assertNotIn("missing/tests.py", request["path"])
        for suffix in ("?query=1", "#anchor"):
            packet["sources"][0]["url"] += suffix
            self.assertIsNone(
                research.followup_test_request(packet, snapshot, analysis)
            )
            packet["sources"][0]["url"] = packet["sources"][0]["url"].removesuffix(
                suffix
            )
        for replacement in ("other/repo", "a/b/main"):
            packet["sources"][0]["url"] = (
                f"https://raw.githubusercontent.com/{replacement}/{revision}/{path}"
            )
            self.assertIsNone(
                research.followup_test_request(packet, snapshot, analysis)
            )
        packet["sources"][0]["url"] = (
            f"https://raw.githubusercontent.com/a/b/{'c' * 40}/{path}"
        )
        self.assertIsNone(research.followup_test_request(packet, snapshot, analysis))

    def test_followup_test_does_not_promote_an_unobserved_anchor(self):
        path = "src/kernel.py"
        packet = {
            "repo": "a/b",
            "sources": [
                {
                    "url": f"https://raw.githubusercontent.com/a/b/{self.context.revision}/{path}",
                    "text": "1: observed kernel definition",
                }
            ],
        }
        snapshot = self.context.snapshot("a/b")
        request = research.followup_test_request(
            packet, snapshot, {"hypothesis": "INVENTED_ENV_VAR bug"}
        )
        self.assertEqual(request["path"], "tests/test_kernel.py")
        self.assertNotIn("exact_hint", request)
        snapshot["files"] = [path]
        self.assertIsNone(research.followup_test_request(packet, snapshot, {}))

    def test_followup_replaces_second_lexical_fetch_with_companion_test(self):
        revision = self.context.revision
        path = "transfer-engine/src/config.cpp"
        test_path = "transfer-engine/tests/config_test.cpp"
        old = {
            "url": f"https://raw.githubusercontent.com/a/b/{revision}/{path}",
            "text": '100: getenv("MC_SLICE_SIZE");',
        }
        self.producer.emit("config", self.spec, [old], "source_audit")
        self.finish(self.jobs()[0])
        calls = []

        def source(repo, commit, path, **kwargs):
            calls.append((path, kwargs))
            return {
                "url": f"https://raw.githubusercontent.com/{repo}/{commit}/{path}",
                "text": path,
            }

        with (
            patch.object(
                self.context,
                "snapshot",
                return_value={
                    "commit": revision,
                    "files": [path, test_path, "conductor/src/config.h"],
                },
            ),
            patch.object(self.context, "source", side_effect=source),
            patch.object(self.context, "duplicate_sources", return_value=[]),
            patch.object(
                research,
                "relevant_paths",
                return_value=[path, "conductor/src/config.h"],
            ),
        ):
            self.assertTrue(self.producer.followup(self.spec, {}))
        self.assertEqual([path for path, _ in calls], [path, test_path])
        self.assertEqual(calls[-1][1]["max_lines"], 80)
        self.assertNotIn(
            "conductor/src/config.h", scout.dumps(json.loads(self.jobs()[-1]["packet"]))
        )

    def parallel_producer(self, context):
        self.value["context_workers"] = 2
        self.value["repos"].append(
            {"repo": "c/d", "source_prefixes": ["src/"], "question": "Check bounds"}
        )
        self.config.write_text(json.dumps(self.value))
        return research.ResearchProducer(self.root, self.config, context=context)

    def test_disk_reserve_blocks_new_public_refills(self):
        self.value["context_workers"] = 2
        self.config.write_text(json.dumps(self.value))
        producer = research.ResearchProducer(
            self.root, self.config, context=self.context, min_free_disk_mb=1024
        )
        with patch.object(research.scout, "available_disk_mb", return_value=512):
            producer.start()
            try:
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline:
                    status_path = self.root / "research.json"
                    if (
                        status_path.exists()
                        and json.loads(status_path.read_text()).get("phase")
                        == "DISK_PAUSED"
                    ):
                        break
                    time.sleep(0.01)
                else:
                    self.fail("producer did not publish disk pause")
                self.assertEqual(self.context.calls, [])
                self.assertEqual(self.jobs(), [])
            finally:
                producer.stop()

    def test_parallel_repository_progress_and_stop_drains_blocked_fetch(self):
        blocked, release, other_finished = (
            threading.Event(),
            threading.Event(),
            threading.Event(),
        )
        original = self.context.snapshot
        calls = []

        def snapshot(repo, ref="main"):
            calls.append(repo)
            if repo == "a/b":
                blocked.set()
                if not release.wait(5):
                    raise TimeoutError("test release did not arrive")
            return original(repo, ref)

        producer = self.parallel_producer(self.context)
        emit = producer.emit

        def observed_emit(*args, **kwargs):
            made = emit(*args, **kwargs)
            if made and args[1]["repo"] == "c/d":
                other_finished.set()
            return made

        with (
            patch.object(self.context, "snapshot", side_effect=snapshot),
            patch.object(producer, "emit", side_effect=observed_emit),
        ):
            producer.start()
            stopper = None
            try:
                self.assertTrue(blocked.wait(2))
                self.assertTrue(other_finished.wait(2))
                # c/d emits while a/b is blocked, without a second a/b refill.
                self.assertEqual(calls.count("a/b"), 1)
                self.assertTrue(
                    any(json.loads(r["packet"])["repo"] == "c/d" for r in self.jobs())
                )
                stopper = threading.Thread(target=producer.stop)
                stopper.start()
                stopper.join(0.1)
                self.assertTrue(stopper.is_alive())
                release.set()
                stopper.join(3)
                self.assertFalse(stopper.is_alive())
                self.assertFalse(
                    any(json.loads(r["packet"])["repo"] == "a/b" for r in self.jobs())
                )
                self.assertFalse(any(call[0] == "a/b" for call in self.context.calls))
                status = json.loads((self.root / "research.json").read_text())
                self.assertEqual(status["phase"], "STOPPED")
                self.assertEqual(status["context_workers"], 2)
                self.assertEqual(status["context_inflight"], 0)
                with scout.connect(self.root) as db:
                    state = json.loads(
                        db.execute(
                            "SELECT value FROM research_meta WHERE key='frontier'"
                        ).fetchone()[0]
                    )
                self.assertEqual(set(state["repos"]), {"a/b", "c/d"})
                self.assertEqual(state["discovery_created"], len(self.jobs()))
            finally:
                release.set()
                producer.stop()
                if stopper:
                    stopper.join(3)

    def test_parallel_emissions_deduplicate_atomically(self):
        barrier = threading.Barrier(8)

        def submit(_):
            barrier.wait(timeout=3)
            return self.producer.emit(
                "same-key",
                self.spec,
                [{"url": "https://github.com/a/b/issues/1", "text": "same"}],
                "issue_triage",
            )

        with ThreadPoolExecutor(max_workers=8) as pool:
            made = list(pool.map(submit, range(8)))
        self.assertEqual(sum(made), 1)
        self.assertEqual(len(self.jobs()), 1)
        self.assertEqual(self.producer.state["discovery_created"], 1)
        with scout.connect(self.root) as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM research_seen").fetchone()[0], 2
            )

    def test_fast_parallel_refills_do_not_wait_for_idle_scan_interval(self):
        self.value["context_workers"] = 2
        self.config.write_text(json.dumps(self.value))
        producer = research.ResearchProducer(
            self.root, self.config, context=self.context
        )
        emitted = threading.Event()
        emit = producer.emit
        count = 0

        def observe(*args, **kwargs):
            nonlocal count
            made = emit(*args, **kwargs)
            count += int(made)
            if count >= 2:
                emitted.set()
            return made

        with patch.object(producer, "emit", side_effect=observe):
            producer.start()
            try:
                self.assertTrue(emitted.wait(2))
            finally:
                producer.stop()

    def test_parallel_coordinator_waits_while_all_context_workers_are_busy(self):
        producer = self.parallel_producer(self.context)
        blocked = threading.Event()
        release = threading.Event()
        calls = 0
        call_lock = threading.Lock()
        original = self.context.snapshot

        def snapshot(repo, ref="main"):
            nonlocal calls
            with call_lock:
                calls += 1
                if calls == 2:
                    blocked.set()
            if not release.wait(5):
                raise TimeoutError("test release did not arrive")
            return original(repo, ref)

        with (
            patch.object(self.context, "snapshot", side_effect=snapshot),
            patch.object(producer, "publish", wraps=producer.publish) as publish,
        ):
            producer.start()
            try:
                self.assertTrue(blocked.wait(2))
                published_while_busy = publish.call_count
                time.sleep(0.75)
                self.assertLessEqual(publish.call_count - published_while_busy, 1)
            finally:
                release.set()
                producer.stop()

    def test_parallel_last_queue_slot_preserves_deferred_source(self):
        for i in range(3):
            self.producer.emit(
                str(i),
                self.spec,
                [{"url": "https://github.com/a/b/issues/1", "text": str(i)}],
                "issue_triage",
            )
        producer = self.parallel_producer(self.context)
        barrier = threading.Barrier(2)
        original = self.context.source

        def source(repo, commit, path, **kwargs):
            if path == "src/kernel.py":
                barrier.wait(timeout=3)
            return original(repo, commit, path, **kwargs)

        progress = [{}, {}]
        specs = producer.config["repos"]
        with patch.object(self.context, "source", side_effect=source):
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [
                    pool.submit(producer.refill, spec, p, 2)
                    for spec, p in zip(specs, progress)
                ]
                made = [f.result() for f in futures]
        # Exactly one admission wins; the loser did not complete a dry scan.
        self.assertCountEqual(made, [True, None])
        self.assertEqual(len(self.jobs()), 4)
        deferred = made.index(None)
        self.assertEqual(progress[deferred].get("source_cursor", 0), 0)
        with scout.connect(self.root) as db:
            db.execute("UPDATE jobs SET state='NO_LEAD'")
        self.assertTrue(producer.refill(specs[deferred], progress[deferred], 2))
        self.assertEqual(len(self.jobs()), 5)

    def test_emit_rolls_back_job_when_transaction_fails(self):
        enqueue = scout.enqueue

        def fail_after_enqueue(*args, **kwargs):
            enqueue(*args, **kwargs)
            raise RuntimeError("injected database operation failure")

        with patch.object(scout, "enqueue", side_effect=fail_after_enqueue):
            with self.assertRaises(RuntimeError):
                self.producer.emit(
                    "rollback",
                    self.spec,
                    [{"url": "https://github.com/a/b/issues/1", "text": "rollback"}],
                    "issue_triage",
                )
        self.assertEqual(len(self.jobs()), 0)
        self.assertEqual(self.producer.state["discovery_created"], 0)
        with scout.connect(self.root) as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM research_seen").fetchone()[0], 0
            )

    def test_snapshot_published_no_model_or_credential_data(self):
        self.producer.publish("READY")
        value = json.loads((self.root / "research.json").read_text())
        self.assertEqual(value["queue_target"], 4)
        self.assertEqual(value["phase"], "READY")
        self.assertEqual(value["goals"][0]["repo"], "a/b")
        self.assertEqual(value["refill_health"], [])

    def test_parallel_refill_health_keeps_error_visible_between_publications(self):
        self.value["context_workers"] = 2
        self.config.write_text(json.dumps(self.value))
        producer = research.ResearchProducer(self.root, self.config, context=self.context)
        error_visible = threading.Event()
        frames = []
        original_publish = producer.publish

        def publish(phase, **kwargs):
            original_publish(phase, **kwargs)
            value = json.loads((self.root / "research.json").read_text())
            rows = value["refill_health"]
            if any(r["state"] == "ERROR_BACKOFF" for r in rows):
                frames.append(value)
                if len(frames) == 2:
                    error_visible.set()

        with (
            patch.object(producer, "refill", side_effect=ValueError("private token or URL")),
            patch.object(producer, "publish", side_effect=publish),
            patch.object(research, "idle_refill_delay", return_value=0.01),
        ):
            producer.start()
            try:
                self.assertTrue(error_visible.wait(2))
            finally:
                producer.stop()
        self.assertEqual(frames[0]["refill_health"][0]["error_code"], "ValueError:other")
        self.assertIsNone(frames[1]["last_error"])
        self.assertEqual(frames[1]["refill_health"][0]["state"], "ERROR_BACKOFF")
        self.assertNotIn("private token", json.dumps(frames))
        self.assertEqual(json.loads((self.root / "research.json").read_text())["refill_health"], [])

    def test_completion_requires_persisted_eligible_result(self):
        self.producer.issue(self.spec, {})
        row = self.jobs()[0]
        receipt = dict(job_id=row["id"], state="REVIEW")
        self.assertFalse(self.producer.notify_completion(receipt))
        self.finish(row)
        self.assertTrue(self.producer.notify_completion(receipt))
        self.assertTrue(self.producer.notify_completion(receipt))
        self.assertEqual(self.producer.completed_repos, {"a/b"})
        self.assertTrue(self.producer.refill_wake.is_set())
        self.assertFalse(self.producer.notify_completion(dict(receipt, state="FAILED")))
        self.assertFalse(self.producer.notify_completion(dict(receipt, job_id="absent")))

    def test_completion_does_not_reopen_other_repo_or_exhausted_chain(self):
        self.producer.issue(self.spec, {})
        row = self.jobs()[0]
        self.finish(row)
        packet = json.loads(row["packet"])
        for update in ({"repo": "other/repo"}, {"research": {"depth": 2}}):
            with scout.connect(self.root) as db:
                db.execute("UPDATE jobs SET packet=? WHERE id=?", (json.dumps(dict(packet, **update)), row["id"]))
            self.assertFalse(self.producer.notify_completion(dict(job_id=row["id"], state="REVIEW")))
        self.assertEqual(self.producer.completed_repos, set())

    def test_completion_clears_only_empty_backoff_and_survives_active_refill(self):
        producer = self.producer
        ready = {"a/b": time.monotonic() + 120, "c/d": time.monotonic() + 120}
        empty = {"a/b": 6, "c/d": 6}
        producer.completed_repos.add("a/b")
        producer.wake_completed_refills(ready, empty, {"a/b"}, set())
        self.assertIn("a/b", producer.completed_repos)
        producer.wake_completed_refills(ready, empty, set(), set())
        self.assertEqual(set(ready), {"c/d"})
        self.assertEqual(empty, {"c/d": 6})
        self.assertEqual(producer.completed_repos, set())

    def test_completion_preserves_transport_backoff(self):
        ready = {"a/b": time.monotonic() + 60}
        empty = {"a/b": 6}
        self.producer.completed_repos.add("a/b")
        self.producer.wake_completed_refills(ready, empty, set(), {"a/b"})
        self.assertIn("a/b", ready)
        self.assertIn("a/b", self.producer.completed_repos)
        ready["a/b"] = time.monotonic() - 1
        self.producer.wake_completed_refills(ready, empty, set(), {"a/b"})
        self.assertEqual(ready, {})
        self.assertEqual(self.producer.completed_repos, set())

    def test_parallel_completion_wakes_a_sleeping_empty_frontier(self):
        self.producer.issue(self.spec, {})
        row = self.jobs()[0]
        self.value["context_workers"] = 2
        self.config.write_text(json.dumps(self.value))
        producer = research.ResearchProducer(self.root, self.config, context=self.context)
        waiting = threading.Event()
        emitted = threading.Event()
        can_follow_up = threading.Event()
        original_publish, original_emit = producer.publish, producer.emit

        def refill(spec, progress, first, batch_size=1):
            if can_follow_up.is_set():
                return producer.followup(spec, progress)
            return False

        def publish(phase, **kwargs):
            original_publish(phase, **kwargs)
            if phase == "WAITING_FOR_NEW_EVIDENCE":
                waiting.set()

        def emit(*args, **kwargs):
            made = original_emit(*args, **kwargs)
            if made:
                emitted.set()
            return made

        with (
            patch.object(producer, "refill", side_effect=refill),
            patch.object(producer, "publish", side_effect=publish),
            patch.object(producer, "emit", side_effect=emit),
            patch.object(research, "refill_retry_delay", return_value=120),
        ):
            producer.start()
            try:
                self.assertTrue(waiting.wait(2))
                self.finish(row)
                can_follow_up.set()
                self.assertTrue(producer.notify_completion(dict(job_id=row["id"], state="REVIEW")))
                self.assertTrue(emitted.wait(2), "Completion must not wait for the 120s empty backoff")
            finally:
                producer.stop()
        self.assertEqual(len(self.jobs()), 2)

    def test_transient_dashboard_permission_does_not_stop_research(self):
        with patch.object(
            self.producer, "_publish", side_effect=PermissionError("reader open")
        ):
            self.producer.publish("REFILLING")
        self.producer.publish("READY")
        value = json.loads((self.root / "research.json").read_text())
        self.assertEqual(value["phase"], "READY")

    def test_unsupported_source_does_not_stall_frontier(self):
        progress = {}
        with patch.object(
            self.context,
            "source",
            side_effect=ValueError("binary source is not supported"),
        ):
            self.assertFalse(self.producer.source_audit(self.spec, progress))
        self.assertEqual(progress["skipped_sources"], 1)
        self.assertGreater(progress["sources_after"], time.time())

    def test_stop_during_context_prevents_later_fetch_and_enqueue(self):
        self.producer.issue(self.spec, {})
        self.finish(self.jobs()[0])
        original = self.context.issue_sources

        def cancel(*args):
            self.producer.halt.set()
            return original(*args)

        with (
            patch.object(self.context, "issue_sources", side_effect=cancel),
            patch.object(self.context, "duplicate_sources") as duplicate,
        ):
            self.assertFalse(self.producer.followup(self.spec, {}))
        duplicate.assert_not_called()
        self.assertEqual(len(self.jobs()), 1)

    def test_duplicate_search_does_not_replace_full_issue_context(self):
        self.producer.emit(
            "one",
            self.spec,
            [
                {"url": "https://github.com/a/b/issues/1", "text": "full source"},
                {"url": "https://github.com/a/b/issues/1", "text": "search snippet"},
            ],
            "source_followup",
        )
        self.assertEqual(
            json.loads(self.jobs()[0]["packet"])["sources"][0]["text"], "full source"
        )

    def test_cli_rejects_two_producers_and_once(self):
        with self.assertRaises(SystemExit):
            scout.main(
                [
                    "--root",
                    str(self.root),
                    "run",
                    "--kimi-python",
                    sys.executable,
                    "--research",
                    str(self.config),
                    "--feeds",
                    "unused",
                ]
            )
        self.assertEqual(
            scout.main(
                [
                    "--root",
                    str(self.root),
                    "run",
                    "--kimi-python",
                    sys.executable,
                    "--research",
                    str(self.config),
                    "--once",
                ]
            ),
            2,
        )


class ChangedEnvelopeTests(unittest.TestCase):
    def test_in_prefix_change_boundaries_move_ahead_without_losing_prefix_slots(self):
        old = [f"value_{i}" for i in range(1100)]
        new = list(old)
        new[240], new[720] = "first changed", "last changed"
        plan = research.changed_envelope_windows("\n".join(old), "\n".join(new), 8)
        self.assertEqual(plan['starts'][:3], [1, 241, 721])
        self.assertEqual(set(plan['starts']), {1 + i * 120 for i in range(8)})
        self.assertEqual(len(plan['starts']), 8)

    def test_single_in_prefix_boundary_keeps_every_original_window_once(self):
        for windows in (2, 3, 12, 32):
            old = [f"value_{i}" for i in range(windows * 120 + 20)]
            for line in (121, windows * 120):
                new = list(old)
                new[line - 1] = "changed"
                with self.subTest(windows=windows, line=line):
                    plan = research.changed_envelope_windows("\n".join(old), "\n".join(new), windows)
                    self.assertEqual(plan['starts'][:2], [1, 1 + ((line - 1) // 120) * 120])
                    self.assertEqual(set(plan['starts']), {1 + i * 120 for i in range(windows)})
                    self.assertEqual(len(plan['starts']), windows)

    def test_late_replacement_insertion_and_deletion_use_existing_slots(self):
        old = [f"value_{i}" for i in range(900)]
        replaced = list(old)
        replaced[850] = "changed"
        for new in (replaced, old[:850] + ["inserted"] + old[850:], old[:850] + old[851:]):
            plan = research.changed_envelope_windows("\n".join(old), "\n".join(new), 3)
            self.assertEqual(len(plan["starts"]), 3)
            self.assertEqual(plan["starts"][0], 1)
            self.assertEqual(plan["selection"], "CHANGED_ENVELOPE")
            target = min(len(new), plan["changed_new_start"])
            self.assertTrue(any(start <= target < start + 120 for start in plan["starts"]))
            self.assertEqual(len(plan["starts"]), len(set(plan["starts"])))

    def test_prefix_cache_and_single_window_fallbacks_are_not_hidden_diffs(self):
        before = "\n".join(f"x{i}" for i in range(800))
        cases = [(None, before, 3, "CACHED_PAIR_UNAVAILABLE"),
                 (before, before, 3, "SAME_LOGICAL_LINES"),
                 (before, before + "\nchanged", 1, "PREFIX_ONLY_NO_SLOT"),
                 (before, "", 3, "EMPTY_CURRENT"),
                 (before, "\x00", 3, "CACHED_PAIR_UNSUPPORTED"),
                 (before, "é" * (512 * 1024), 3, "CACHED_PAIR_UNSUPPORTED")]
        for old, new, windows, expected in cases:
            with self.subTest(expected=expected):
                plan = research.changed_envelope_windows(old, new, windows)
                self.assertEqual(plan["selection"], expected)
                self.assertEqual(plan["starts"], [1 + 120 * i for i in range(windows)])

    def test_coarse_boundaries_disclose_interior_unknown_and_bind_raw_text(self):
        old = [str(i) for i in range(3000)]
        new = list(old)
        new[30], new[1700], new[2900] = "first", "interior", "last"
        plan = research.changed_envelope_windows("\n".join(old), "\n".join(new), 3)
        self.assertEqual(plan["changed_new_start"], 31)
        self.assertEqual(plan["changed_new_end"], 2901)
        self.assertEqual(plan["starts"], [1, 2871, 121])
        self.assertFalse(any(start <= 1701 < start + 120 for start in plan["starts"]))
        self.assertNotEqual(plan["before_sha256"], plan["after_sha256"])


if __name__ == "__main__":
    unittest.main()
