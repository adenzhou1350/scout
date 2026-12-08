"""Budget the actual model prompt, including the existing evidence delimiter."""
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import kimi_scout as scout
import kimi_scout_research as research
from test_kimi_scout_research import Context

HEADER = "\nUNTRUSTED PUBLIC EVIDENCE PACKET:\n"


class PromptBudgetTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        scout.initialize(self.root)

    def packet_at(self, actual_bytes, unicode=False):
        packet = {"name": "boundary", "question": "Inspect source only.",
                  "sources": [{"url": "https://github.com/a/b/issues/42",
                               "text": "参数🙂" if unicode else ""}]}
        remaining = actual_bytes - len((scout.SYSTEM + HEADER + scout.dumps(packet)).encode())
        self.assertGreaterEqual(remaining, 0)
        packet["sources"][0]["text"] += "x" * remaining
        self.assertEqual(len((scout.SYSTEM + HEADER + scout.dumps(packet)).encode()), actual_bytes)
        return packet

    def test_enqueue_rejects_the_observed_seven_byte_overflow(self):
        packet = self.packet_at(scout.MAX_INPUT_BYTES + 7)
        # The old system+JSON-only calculation admits this actual overflow.
        self.assertLessEqual(len((scout.SYSTEM + scout.dumps(packet)).encode()), scout.MAX_INPUT_BYTES)
        with self.assertRaisesRegex(ValueError, "input budget"):
            scout.enqueue(self.root, packet)
        with scout.connect(self.root) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM jobs").fetchone()[0], 0)

    def test_unicode_overflow_is_measured_in_utf8_not_characters(self):
        with self.assertRaisesRegex(ValueError, "input budget"):
            scout.enqueue(self.root, self.packet_at(scout.MAX_INPUT_BYTES + 1, unicode=True))

    def test_exact_boundary_reaches_the_backend_unchanged(self):
        packet = self.packet_at(scout.MAX_INPUT_BYTES, unicode=True)
        scout.enqueue(self.root, packet)
        job = scout.claim(self.root, 10, 200000, 2048)
        observed = []

        def respond(request, *unused):
            observed.append(request)
            answer = dict(decision="no_lead", title="No verified defect", hypothesis="",
                          baseline="Source only", next_check="", duplicate_risk="Unknown",
                          uncertainty="Not executed", knowledge_suggestion="", evidence=[])
            return SimpleNamespace(returncode=0, stdout=json.dumps({
                "ok": True, "text": json.dumps(answer),
                "usage": {"total_tokens": 12},
                "tools_advertised": 0, "tool_calls_executed": 0,
            }))

        result = scout.execute(self.root, job, sys.executable, 30, 2048,
                               backend_pool=SimpleNamespace(run=respond))
        self.assertEqual(result["state"], "NO_LEAD")
        self.assertEqual(len(observed), 1)
        expected = scout.SYSTEM + HEADER + job["packet"]
        self.assertEqual(observed[0]["prompt"], expected)
        self.assertEqual(len(expected.encode()), scout.MAX_INPUT_BYTES)
        saved = json.loads((self.root / "results" / (job["id"] + ".request.json")).read_text(encoding="utf-8"))
        self.assertEqual(saved, observed[0])

    def test_producer_packs_for_the_same_prompt_the_worker_sends(self):
        spec = {"repo": "a/b", "source_prefixes": ["src/"], "question": "Inspect source."}
        config = self.root / "config.json"
        config.write_text(json.dumps({"objective": "Source review", "queue_target": 4,
                                      "repos": [spec]}))
        producer = research.ResearchProducer(self.root, config, context=Context())
        producer.lessons = []
        source = {"url": "https://raw.githubusercontent.com/a/b/" + "a" * 40 + "/src/a.py",
                  "text": "x"}
        with patch.object(research, "lesson_suggestions", return_value={"status": "NO_MATCH"}):
            self.assertTrue(producer.emit("small", spec, [source], "source_audit"))
            with scout.connect(self.root) as db:
                packet = json.loads(db.execute("SELECT packet FROM jobs").fetchone()[0])
            # Fingerprint/name lengths stay fixed; only this source text grows.
            fill = scout.MAX_INPUT_BYTES - 7 - len((scout.SYSTEM + scout.dumps(packet)).encode())
            large = {**source, "text": "x" * (1 + fill)}
            self.assertTrue(producer.emit("large", spec, [large], "source_audit"))
        with scout.connect(self.root) as db:
            packet_json = db.execute("SELECT packet FROM jobs ORDER BY created DESC,rowid DESC LIMIT 1").fetchone()[0]
        self.assertLessEqual(len((scout.SYSTEM + HEADER + packet_json).encode()), scout.MAX_INPUT_BYTES)


if __name__ == "__main__":
    unittest.main()
