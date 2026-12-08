"""Keep a small cited immutable definition when issue follow-up reads its caller."""

import copy
import hashlib
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import kimi_scout as scout
import kimi_scout_research as research
from kimi_scout_context import PublicContext
from scout_requested_definition import retained_cited_definition


class CitedDefinitionBoundsTests(unittest.TestCase):
    def setUp(self):
        self.repo, self.pin = "public/project", "a" * 40
        self.raw = "@cached\ndef helper(value):\n    return value + 1\n"
        body = self.raw.encode()
        self.snapshot = {
            "commit": self.pin,
            "files": ["helper.py", "caller.py"],
            "blobs": {
                "helper.py": hashlib.sha1(
                    b"blob " + str(len(body)).encode() + b"\0" + body
                ).hexdigest()
            },
        }
        self.url = f"https://raw.githubusercontent.com/{self.repo}/{self.pin}/helper.py"
        self.source = {
            "url": self.url,
            "text": "1: @cached\n2: def helper(value):\n3:     return value + 1",
            "start_line": 1,
            "end_line": 3,
            "total_lines": 3,
            "requested_definition": {"name": "helper", "start_line": 1, "end_line": 3},
            "requested_definition_complete": True,
            "truncated": False,
        }
        self.packet = {"repo": self.repo, "sources": [self.source]}
        self.analysis = {"evidence": [{"url": self.url, "quote": "return value + 1"}]}
        self.current = [
            {"url": self.url.replace("helper.py", "caller.py"), "text": "new caller"}
        ]
        self.reads = []

    def cached(self, *args):
        self.reads.append(args)
        return self.raw

    def select(self):
        return retained_cited_definition(
            self.packet, self.snapshot, self.current, self.analysis, self.cached
        )

    def test_complete_cited_decorated_definition_keeps_original_bytes_without_mutation(
        self,
    ):
        before = copy.deepcopy((self.packet, self.current))
        kept = self.select()
        self.assertEqual(kept["text"], self.source["text"])
        self.assertEqual((self.packet, self.current), before)
        self.assertEqual(self.reads, [(self.repo, self.pin, "helper.py")])
        self.assertEqual(
            research.retrieval_identity(kept), research.retrieval_identity(self.source)
        )
        self.assertEqual(
            research.evidence_identity(kept), research.evidence_identity(self.source)
        )

    def test_not_cited_or_only_analysis_claim_does_not_carry_source(self):
        for references in (
            [],
            [{"url": self.url, "quote": "an invented statement"}],
            [{"url": self.url + "#claim", "quote": "return value + 1"}],
        ):
            with self.subTest(references=references):
                self.analysis["evidence"] = references
                self.assertIsNone(self.select())
        self.assertEqual(self.reads, [])

    def test_other_revision_repository_mutable_or_already_supplied_source_is_not_reused(
        self,
    ):
        for url in (
            self.url.replace(self.pin, "b" * 40),
            self.url.replace(self.repo, "another/project"),
            f"https://github.com/{self.repo}/issues/7",
            self.url + "?raw=1",
        ):
            with self.subTest(url=url):
                self.packet["sources"] = [{**self.source, "url": url}]
                self.analysis["evidence"] = [{"url": url, "quote": "return value + 1"}]
                self.assertIsNone(self.select())
        self.packet["sources"] = [self.source]
        self.current = [self.source]
        self.assertIsNone(self.select())
        self.assertEqual(self.reads, [])

    def test_missing_or_drifted_cached_blob_cannot_confirm_definition(self):
        for raw in (None, self.raw + "# different\n", "x" * 1_000_001, "broken("):
            with self.subTest(raw=None if raw is None else len(raw)):
                self.assertIsNone(
                    retained_cited_definition(
                        self.packet,
                        self.snapshot,
                        self.current,
                        self.analysis,
                        lambda *args, raw=raw: raw,
                    )
                )

    def test_partial_forged_range_name_or_numbered_text_is_not_complete(self):
        for changes in (
            {"requested_definition_complete": False},
            {"text": self.source["text"][:-1]},
            {"end_line": 2},
            {"total_lines": True},
            {"requested_definition": {"name": "other", "start_line": 1, "end_line": 3}},
            {
                "requested_definition": {
                    "name": "helper",
                    "start_line": True,
                    "end_line": 3,
                }
            },
        ):
            with self.subTest(changes=changes):
                self.packet["sources"] = [{**self.source, **changes}]
                self.assertIsNone(self.select())

    def test_snapshot_membership_and_blob_identity_are_required(self):
        self.snapshot["files"] = ["caller.py"]
        self.assertIsNone(self.select())
        self.snapshot["files"].append("helper.py")
        self.snapshot["blobs"]["helper.py"] = "b" * 40
        self.assertIsNone(self.select())

    def test_large_source_metadata_and_ambiguous_choices_abstain_without_read(self):
        self.packet["sources"] = [{**self.source, "extra": "x" * 4096}]
        self.assertIsNone(self.select())
        self.packet["sources"] = [
            {**self.source, "text": self.source["text"] + "x" * 2048}
        ]
        self.assertIsNone(self.select())
        self.snapshot["files"].append("other.py")
        second = {**self.source, "url": self.url.replace("helper.py", "other.py")}
        self.packet["sources"] = [self.source, second]
        self.analysis["evidence"].append(
            {"url": second["url"], "quote": "return value + 1"}
        )
        self.assertIsNone(self.select())
        self.assertEqual(self.reads, [])

    def test_no_same_pin_code_or_syntax_error_abstains(self):
        self.current = [
            {
                "url": f"https://github.com/{self.repo}/issues/7",
                "text": "mutable report",
            }
        ]
        self.assertIsNone(self.select())
        self.current = [
            {"url": self.url.replace("helper.py", "caller.py"), "text": "new caller"}
        ]
        self.raw = "def helper(value):\n    return (\n"
        body = self.raw.encode()
        self.snapshot["blobs"]["helper.py"] = hashlib.sha1(
            b"blob " + str(len(body)).encode() + b"\0" + body
        ).hexdigest()
        self.source.update(
            text="1: def helper(value):\n2:     return (",
            end_line=2,
            total_lines=2,
            requested_definition={"name": "helper", "start_line": 1, "end_line": 2},
        )
        self.assertIsNone(self.select())


class CitedDefinitionHandoffTests(unittest.TestCase):
    def test_real_issue_followup_keeps_cited_helper_and_fresh_caller_without_more_fetches(
        self,
    ):
        repo, commit = "public/project", "a" * 40
        raw = {
            "helper.py": "def helper(value):\n    return value + 1\n",
            "caller.py": "class Caller:\n    def load(self):\n        return helper(self.value)\n",
            "tests/test_caller.py": "def test_load():\n    assert Caller().load() == 2\n",
        }
        snapshot = {
            "commit": commit,
            "files": list(raw),
            "blobs": {
                name: hashlib.sha1(
                    b"blob " + str(len(text.encode())).encode() + b"\0" + text.encode()
                ).hexdigest()
                for name, text in raw.items()
            },
        }
        helper = {
            "url": f"https://raw.githubusercontent.com/{repo}/{commit}/helper.py",
            "text": "1: def helper(value):\n2:     return value + 1",
            "start_line": 1,
            "end_line": 2,
            "total_lines": 2,
            "truncated": False,
            "requested_definition": {"name": "helper", "start_line": 1, "end_line": 2},
            "requested_definition_complete": True,
        }
        calls = []

        class Context(PublicContext):
            def snapshot(self, *args, **kwargs):
                return snapshot

            def _read(self, *args, **kwargs):
                raise AssertionError("No network permitted")

            def issue(self, repo, number):
                return {
                    "url": f"https://github.com/{repo}/issues/{number}",
                    "text": "A caller may pass a boundary value to helper.",
                }

            def issue_sources(self, repo, number):
                return [self.issue(repo, number)]

            def duplicate_sources(self, *args, **kwargs):
                return []

            def source(self, repo, revision, path, **kwargs):
                calls.append(path)
                return super().source(repo, revision, path, **kwargs)

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            scout.initialize(root)
            context = Context(root)
            for name, text in raw.items():
                scout.write_json(
                    context._cache_path("raw", [repo, commit, name]),
                    {
                        "url": f"https://raw.githubusercontent.com/{repo}/{commit}/{name}",
                        "text": text,
                    },
                )
            config = root / "config.json"
            config.write_text(
                json.dumps(
                    {
                        "objective": "Offline handoff",
                        "queue_target": 4,
                        "repos": [
                            {
                                "repo": repo,
                                "source_prefixes": ["caller.py"],
                                "question": "Inspect actual callers",
                            }
                        ],
                    }
                )
            )
            parent = {
                "name": "parent",
                "repo": repo,
                "sources": [context.issue(repo, 7), helper],
                "focus_issue": 7,
                "research": {
                    "stage": "source_followup",
                    "depth": 1,
                    "root_job_id": "frozen-root",
                },
            }
            job = scout.enqueue(root, parent)
            analysis = {
                "title": "Helper contract",
                "decision": "lead",
                "hypothesis": "Check a supported call",
                "next_check": "definition(Caller.load)",
                "evidence": [{"url": helper["url"], "quote": "return value + 1"}],
            }
            with scout.connect(root) as db:
                db.execute(
                    "UPDATE jobs SET state='REVIEW',finished=?,result=? WHERE id=?",
                    (time.time(), scout.dumps({"analysis": analysis}), job),
                )
            with (
                patch.object(
                    research, "lesson_suggestions", return_value={"status": "NO_MATCH"}
                ),
                patch.object(
                    research, "relevant_paths", return_value=["caller.py", "helper.py"]
                ),
                patch.object(
                    research,
                    "followup_test_request",
                    return_value={"path": "tests/test_caller.py", "max_lines": 80},
                ),
                patch.object(
                    research.ResearchProducer, "issue_pr_context", return_value=None
                ),
            ):
                producer = research.ResearchProducer(root, config, context=context)
                producer.lessons = []
                self.assertTrue(producer.followup(producer.config["repos"][0], {}))
            with scout.connect(root) as db:
                delivered = json.loads(
                    db.execute(
                        "SELECT packet FROM jobs WHERE id!=?", (job,)
                    ).fetchone()[0]
                )
            self.assertEqual(calls, ["caller.py", "tests/test_caller.py"])
            supplied = {s["url"]: s["text"] for s in delivered["sources"]}
            self.assertIn(helper["url"], supplied)
            self.assertEqual(supplied[helper["url"]], helper["text"])
            self.assertTrue(
                any("return helper(self.value)" in text for text in supplied.values())
            )
            self.assertTrue(
                any("assert Caller().load()" in text for text in supplied.values())
            )
            self.assertLessEqual(
                len((scout.SYSTEM + scout.dumps(delivered)).encode()),
                scout.MAX_INPUT_BYTES,
            )


if __name__ == "__main__":
    unittest.main()
