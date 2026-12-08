"""Citation resolution through the real worker; no model or network calls."""
import copy
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_kimi_scout import packet, result, scout

PARENT = "https://github.com/a/b/issues/42"
COMMENT = PARENT + "#issuecomment-51"
QUOTE = "The configuration workaround held here."


class CommentCitationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        scout.initialize(self.root)

    def run_answer(self, sources=None, refs=None):
        source = packet()
        source["sources"] = sources if sources is not None else [
            {"url": PARENT, "text": "Initial failure report"},
            {"url": COMMENT, "text": QUOTE},
        ]
        value = result()
        value["evidence"] = refs if refs is not None else [{"url": PARENT, "quote": QUOTE}]
        original = copy.deepcopy(value)
        text = json.dumps(value)
        scout.enqueue(self.root, source)
        job = scout.claim(self.root, 12, 200000, 2048)
        response = dict(ok=True, text=text, tools_advertised=0, tool_calls_executed=0,
                        finish_reason="stop", usage={"total_tokens": 321})
        with patch.object(scout.subprocess, "run", return_value=
                          subprocess.CompletedProcess([], 0, json.dumps(response), "")) as backend:
            receipt = scout.execute(self.root, job, sys.executable, 30, 2048)
        self.assertEqual(backend.call_count, 1)
        request = json.loads(backend.call_args.kwargs["input"])
        self.assertEqual(request["max_output_tokens"], 2048)
        self.assertEqual(receipt["charged_tokens_or_reservation"], 321)
        raw = json.loads((self.root / "results" / f"{job['id']}.answer.json").read_text())
        self.assertEqual(raw["text"], text)
        self.assertTrue(raw["untrusted"])
        self.assertEqual(value, original)
        with scout.connect(self.root) as db:
            row = db.execute("SELECT state,result,packet FROM jobs WHERE id=?", (job["id"],)).fetchone()
        self.assertEqual(json.loads(row["packet"]), source)
        stored = json.loads(row["result"])
        self.assertEqual(row["state"], receipt["state"])
        self.assertFalse(stored["qualified"])
        return receipt, stored, original, source

    def assert_failed(self, *args, **kwargs):
        receipt, stored, _, _ = self.run_answer(*args, **kwargs)
        self.assertEqual(receipt["state"], "FAILED")
        self.assertNotIn("analysis", stored)
        self.assertNotIn("citation_repairs", stored)

    def test_unique_supplied_comment_retains_raw_answer_and_strict_attribution(self):
        receipt, stored, original, source = self.run_answer()
        self.assertEqual(receipt["state"], "REVIEW")
        corrected = copy.deepcopy(original)
        corrected["evidence"][0]["url"] = COMMENT
        self.assertEqual(stored["analysis"], corrected)
        self.assertEqual(scout.validate_result(corrected, source), corrected)
        with self.assertRaisesRegex(ValueError, "not a supplied excerpt"):
            scout.validate_result(original, source)
        self.assertEqual(stored["citation_repairs"], [{
            "from_url": PARENT, "to_url": COMMENT,
            "quote_sha256": hashlib.sha256(QUOTE.encode()).hexdigest(),
            "basis": "unique_supplied_same_issue_comment",
        }])

    def test_already_grounded_parent_needs_no_repair(self):
        receipt, stored, original, _ = self.run_answer([
            {"url": PARENT, "text": QUOTE}, {"url": COMMENT, "text": QUOTE},
        ])
        self.assertEqual(receipt["state"], "REVIEW")
        self.assertEqual(stored["analysis"], original)
        self.assertNotIn("citation_repairs", stored)

    def test_two_matching_comments_stay_ambiguous(self):
        self.assert_failed([
            {"url": PARENT, "text": "report"}, {"url": COMMENT, "text": QUOTE},
            {"url": PARENT + "#issuecomment-52", "text": QUOTE},
        ])

    def test_explicit_wrong_comment_is_not_reattributed(self):
        self.assert_failed([
            {"url": PARENT, "text": "report"}, {"url": COMMENT, "text": QUOTE},
            {"url": PARENT + "#issuecomment-52", "text": "unrelated"},
        ], [{"url": PARENT + "#issuecomment-52", "quote": QUOTE}])

    def test_other_issue_cannot_supply_the_quote(self):
        self.assert_failed([
            {"url": PARENT, "text": "report"},
            {"url": "https://github.com/a/b/issues/43#issuecomment-51", "text": QUOTE},
        ])

    def test_unsupplied_parent_url_stays_invalid(self):
        self.assert_failed([{"url": COMMENT, "text": QUOTE}])

    def test_invented_comment_marker_stays_invalid(self):
        self.assert_failed([
            {"url": PARENT, "text": "report"},
            {"url": COMMENT, "text": "the interleave, which is batch-capable."},
        ], [{"url": PARENT, "quote": "# batch-capable."}])

    def test_partial_windows_are_not_concatenated(self):
        self.assert_failed([
            {"url": PARENT, "text": "report"},
            {"url": COMMENT, "text": "The configuration"},
            {"url": COMMENT, "text": "workaround held here."},
        ])

    def test_duplicate_windows_of_one_comment_are_not_two_sources(self):
        receipt, stored, _, _ = self.run_answer([
            {"url": PARENT, "text": "report"},
            {"url": COMMENT, "text": QUOTE}, {"url": COMMENT, "text": QUOTE},
        ])
        self.assertEqual(receipt["state"], "REVIEW")
        self.assertEqual(stored["citation_repairs"][0]["to_url"], COMMENT)

    def test_overlong_quote_is_not_shortened(self):
        quote = "a" * 301
        self.assert_failed([
            {"url": PARENT, "text": "report"}, {"url": COMMENT, "text": quote},
        ], [{"url": PARENT, "quote": quote}])

    def test_noncanonical_comment_locator_is_not_invented(self):
        self.assert_failed([
            {"url": PARENT, "text": "report"},
            {"url": PARENT + "#issuecomment-0", "text": QUOTE},
        ])

    def test_other_invalid_reference_keeps_entire_answer_failed(self):
        self.assert_failed(refs=[
            {"url": PARENT, "quote": QUOTE},
            {"url": COMMENT, "quote": "invented benchmark result"},
        ])


if __name__ == "__main__":
    unittest.main()
