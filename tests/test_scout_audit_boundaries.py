"""Complete lexical edges only when original evidence and budgets survive."""

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import kimi_scout as scout
import kimi_scout_research as research
from kimi_scout_context import PublicContext, _git_blob_id
from scout_audit_context import contextual_audit_boundaries

REPO, COMMIT, PATH = "owner/project", "a" * 40, "src/runner.py"
RAW = """class Ops:
    @classmethod
    def choose(cls, value):
        if value < 0:
            raise ValueError(value)
        # visible middle
        result = value + 1
        return result
# after"""


class AuditBoundaryTests(unittest.TestCase):
    def acquire(self, raw=RAW, start=6, count=2):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        context = PublicContext(tmp.name)
        snapshot = {"files": [PATH], "blobs": {PATH: _git_blob_id(raw.encode())}}
        with patch.object(context, "snapshot", return_value=snapshot), patch.object(
            context, "_read", return_value=raw
        ):
            source = context.source(REPO, COMMIT, PATH, start=start, max_lines=count)
        return context, source

    def test_guard_and_decorator_restored_without_changing_original_lines(self):
        context, source = self.acquire()
        original = copy.deepcopy(source)
        with patch.object(context, "_read", side_effect=AssertionError("network")), \
                patch.object(context, "source", side_effect=AssertionError("fetch")):
            result = contextual_audit_boundaries(context, REPO, COMMIT, PATH, source)
        self.assertEqual(source, original)
        self.assertIn(source["text"], result["text"])
        self.assertIn("2:     @classmethod", result["text"])
        self.assertIn("4:         if value < 0:", result["text"])
        self.assertIn("8:         return result", result["text"])
        self.assertEqual((result["start_line"], result["end_line"]), (2, 8))
        self.assertEqual(result["python_edge_context"]["definitions"], [
            {"qualified_name": "Ops.choose", "start_line": 2, "end_line": 8}
        ])
        self.assertTrue(result["truncated"])  # Module/class not complete.

    def test_both_edges_completed_and_intervening_evidence_retained(self):
        raw = "def f(x):\n    if not x:\n        return 0\n    return x\n# between\ndef g(x):\n    if x:\n        return x\n    return None\n"
        context, source = self.acquire(raw, start=3, count=5)
        result = contextual_audit_boundaries(context, REPO, COMMIT, PATH, source)
        self.assertIn(source["text"], result["text"])
        self.assertIn("5: # between", result["text"])
        self.assertFalse(result["truncated"])
        self.assertEqual([d["qualified_name"] for d in result["python_edge_context"]["definitions"]], ["f", "g"])

    def test_uncertain_identity_or_partial_numbered_line_abstains(self):
        context, source = self.acquire()
        for mutate in (
            lambda s: s.update(text=s["text"][:-1]),
            lambda s: s.update(total_lines=500),
            lambda s: s.update(url=s["url"].replace(COMMIT, "b" * 40)),
            lambda s: s.update(start_line=True),
        ):
            with self.subTest(mutate=mutate):
                changed = copy.deepcopy(source)
                mutate(changed)
                self.assertIs(contextual_audit_boundaries(context, REPO, COMMIT, PATH, changed), changed)
        with patch.object(context, "cached_source_text", return_value=None):
            self.assertIs(contextual_audit_boundaries(context, REPO, COMMIT, PATH, source), source)
        for error in (OSError("cache unavailable"), ValueError("invalid cached bytes")):
            with patch.object(context, "cached_source_text", side_effect=error):
                self.assertIs(contextual_audit_boundaries(context, REPO, COMMIT, PATH, source), source)

    def test_oversized_body_abstains_without_partial_completion(self):
        for raw in (
            "def f():\n" + "    # padding\n" * 161 + "    return 1\n",
            "def f():\n" + ("    # " + "x" * 1000 + "\n") * 12 + "    return 1\n",
        ):
            with self.subTest(length=len(raw)):
                context, source = self.acquire(raw, start=5, count=2)
                self.assertIs(contextual_audit_boundaries(context, REPO, COMMIT, PATH, source), source)

    def test_complete_functions_and_invalid_syntax_do_not_change_discovery(self):
        for raw in ("def f():\n    return 1\n", "def broken(:\n    return 1\n"):
            context, source = self.acquire(raw, start=1, count=2)
            self.assertIs(contextual_audit_boundaries(context, REPO, COMMIT, PATH, source), source)

    def emit_packet(self, *, limit=None, expand=True, stage="source_audit"):
        context, source = self.acquire()
        root = Path(context.cache).parent
        config = root / "config.json"
        config.write_text(json.dumps({"objective": "inspect source", "queue_target": 4,
            "repos": [{"repo": REPO, "question": "Check the contract", "source_prefixes": ["src/"]}]}))
        scout.initialize(root)
        producer = research.ResearchProducer(root, config, context=context)
        companion = {"url": f"https://github.com/{REPO}/issues/1", "text": "Keep this reported caller contract unchanged.", "truncated": False}
        with patch.object(scout, "MAX_INPUT_BYTES", limit or scout.MAX_INPUT_BYTES), \
                patch.object(context, "_read", side_effect=AssertionError("network")), \
                patch.object(research, "contextual_audit_boundaries", wraps=contextual_audit_boundaries if expand else lambda *a: a[-1]):
            self.assertTrue(producer.emit("original-window-key", producer.config["repos"][0],
                                          [source, companion], stage, question="Read this source"))
            self.assertFalse(producer.emit("original-window-key", producer.config["repos"][0],
                                           [source, companion], stage, question="Read this source"))
        with scout.connect(root) as db:
            rows = db.execute("SELECT state,packet FROM jobs").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["state"], "PENDING")
        self.assertTrue(producer.seen("original-window-key"))
        return source, companion, json.loads(rows[0]["packet"])

    def test_final_emitter_preserves_other_evidence_and_dedup_key(self):
        source, companion, packet = self.emit_packet()
        self.assertIn(source["text"], packet["sources"][0]["text"])
        self.assertIn("python_edge_context", packet["sources"][0])
        self.assertEqual(packet["sources"][1], companion)
        self.assertLessEqual(len(scout.build_prompt(scout.dumps(packet)).encode()), scout.MAX_INPUT_BYTES)

    def test_final_packet_capacity_keeps_exact_original_instead_of_trimming(self):
        source, _, baseline = self.emit_packet(expand=False)
        limit = len(scout.build_prompt(scout.dumps(baseline)).encode()) + 1
        _, _, observed = self.emit_packet(limit=limit)
        self.assertEqual(observed, baseline)
        self.assertEqual(observed["sources"][0], source)

    def test_followup_stage_keeps_requested_window_unchanged(self):
        source, _, packet = self.emit_packet(stage="source_followup")
        self.assertEqual(packet["sources"][0], source)


if __name__ == "__main__":
    unittest.main()
