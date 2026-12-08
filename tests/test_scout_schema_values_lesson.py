"""Scoped advice retrieval, not a second claim of native backend correctness."""

import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from scout_lesson_context import fit_lesson_context, lesson_suggestions


class SchemaValuesLessonTests(unittest.TestCase):
    def test_exact_source_retrieves_scoped_lesson_over_generic_advice(self):
        result = lesson_suggestions(
            "source_audit backend_xgrammar.py native correctness dependency validation",
            source_urls=[
                "https://raw.githubusercontent.com/vllm-project/vllm/"
                "90c4a1a73eecea0428ee4303ad96c9fdeaac3f80/"
                "vllm/v1/structured_output/backend_xgrammar.py"
            ],
        )
        self.assertTrue(result["source_path_match"])
        card = result["matches"][0]
        self.assertEqual(card["id"], "schema-values-are-not-all-subschemas")
        self.assertIn("Existing PR57592", card["lesson"])
        self.assertIn("$ref targeting #/default", card["lesson"])
        self.assertIn("first const/enum probes failed", card["avoid_when"])
        self.assertIn("not the proposed PR head", card["avoid_when"])
        packet = {"sources": [{"text": "x" * 17933}], "lesson_suggestions": result}
        fit_lesson_context(packet, 24000)
        self.assertIn("lesson_suggestions", packet)
        self.assertLess(len(json.dumps(packet).encode()), 24000)

    def test_advice_never_displaces_primary_evidence(self):
        primary = "x" * 23999
        packet = {"sources": [{"text": primary}], "lesson_suggestions": {
            "status": "ADVISORY_MATCH", "matches": [{"id": "advisory"}],
        }}
        fit_lesson_context(packet, 24000)
        self.assertNotIn("lesson_suggestions", packet)
        self.assertEqual(packet["sources"][0]["text"], primary)


if __name__ == "__main__":
    unittest.main()
