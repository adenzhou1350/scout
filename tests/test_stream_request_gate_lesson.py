"""Native case advice is retrievable without becoming an execution verdict."""

import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import knowledge_notes
from scout_lesson_context import MAX_CARD_BYTES, lesson_suggestions


class StreamRequestGateLessonTests(unittest.TestCase):
    def test_both_source_paths_retrieve_the_complete_scoped_lesson(self):
        for filename in ("stream_processor.py", "message_assembly.py"):
            with self.subTest(source=filename):
                result = lesson_suggestions(
                    "stream batch tool_choice explicit null request normalization",
                    source_urls=[
                        "https://github.com/vllm-project/vllm/blob/"
                        "325fb355fd3b9b4445f844515abe8762168db309/"
                        "vllm/entrypoints/openai/chat_completion/" + filename
                    ],
                )
                self.assertEqual(result["status"], "ADVISORY_MATCH")
                self.assertTrue(result["source_path_match"])
                self.assertEqual(result["oversized_matches_omitted"], 0)
                card = result["matches"][0]
                self.assertEqual(card["id"], "stream-batch-request-gate-parity")
                knowledge_notes.validate(card)
                self.assertLessEqual(
                    len(json.dumps(card, ensure_ascii=False).encode()), MAX_CARD_BYTES
                )
                self.assertIn("actual request type", card["lesson"])
                self.assertIn("post-parse gate", card["lesson"])
                self.assertIn("does not prove", card["avoid_when"])
                self.assertIn("not whole-commit", card["avoid_when"])
                self.assertIn("official pytest", card["avoid_when"])
                self.assertNotIn("qualified", result)
                self.assertNotIn("ready", result)
                self.assertTrue(any("/pull/54321" in e["url"] for e in card["evidence"]))

    def test_lexical_lookup_keeps_null_and_omission_contract_distinct(self):
        result = lesson_suggestions(
            "stream batch request gates explicit null omission tool_choice"
        )
        self.assertEqual(result["status"], "ADVISORY_MATCH")
        card = result["matches"][0]
        self.assertEqual(card["id"], "stream-batch-request-gate-parity")
        self.assertIn("need not replace explicit null", card["lesson"])
        self.assertIn("not restoring", card["avoid_when"])
        self.assertIn("does not establish", result["caution"])


if __name__ == "__main__":
    unittest.main()
