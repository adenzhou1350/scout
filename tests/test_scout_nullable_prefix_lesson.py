"""Retrieve source-specific advice without promoting a local fix to Ready."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from scout_lesson_context import lesson_suggestions


class NullablePrefixLessonTests(unittest.TestCase):
    def test_source_affinity_preserves_native_dialect_and_readiness_limits(self):
        result = lesson_suggestions(
            "outlines regex lazy repeat anchor validation",
            source_urls=[
                "https://raw.githubusercontent.com/vllm-project/vllm/"
                "90c4a1a73eecea0428ee4303ad96c9fdeaac3f80/"
                "vllm/v1/structured_output/backend_outlines.py"
            ],
        )
        self.assertTrue(result["source_path_match"])
        card = result["matches"][0]
        self.assertEqual(card["id"], "nullable-prefix-is-not-guaranteed-consumption")
        self.assertIn("guaranteed consumption", card["lesson"])
        self.assertIn("maximum-zero", card["lesson"])
        self.assertIn("expectation was wrong", card["avoid_when"])
        self.assertIn("not HTTP/GPU testing", card["avoid_when"])
        self.assertIn("real pinned Qwen3-0.6B", card["avoid_when"])
        self.assertIn("separately identified official older build", card["avoid_when"])
        self.assertIn("upstream publication", card["avoid_when"])


if __name__ == "__main__":
    unittest.main()
