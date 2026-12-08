"""Availability checks for cautious route advice, not native/model execution."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from scout_lesson_context import lesson_suggestions


class NativeWheelReuseLessonTests(unittest.TestCase):
    def test_official_build_inputs_advice_keeps_both_commit_identities(self):
        result = lesson_suggestions(
            "native wheel reuse matching build inputs CPU official metadata",
            source_urls=[
                "https://raw.githubusercontent.com/vllm-project/vllm/"
                "90c4a1a73eecea0428ee4303ad96c9fdeaac3f80/"
                "docs/contributing/ci/nightly_builds.md"
            ],
        )
        self.assertTrue(result["source_path_match"])
        card = result["matches"][0]
        self.assertEqual(card["id"], "native-wheel-reuse-needs-build-input-identity")
        self.assertIn("Keep binary-build and Python-source commits separate", card["lesson"])
        self.assertIn("Do not fabricate a version", card["lesson"])
        self.assertIn("not GPU/HTTP/performance", card["avoid_when"])
        self.assertIn("not an independent publisher signature", card["avoid_when"])


if __name__ == "__main__":
    unittest.main()
