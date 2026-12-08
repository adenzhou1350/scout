"""Scoped retrieval and attribution boundaries, not another native reproduction."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from scout_lesson_context import lesson_suggestions


class EVSSliceLessonTests(unittest.TestCase):
    def test_evs_source_advice_distinguishes_static_entry_from_engine(self):
        result = lesson_suggestions(
            "EVS chunked prefill video placeholder slice offset mrope",
            source_urls=[
                "https://raw.githubusercontent.com/vllm-project/vllm/"
                "fc9b7e654643844c1fd17fd54fcd86be86f67e2b/"
                "vllm/multimodal/video_prune/evs.py"
            ],
        )
        self.assertTrue(result["source_path_match"])
        card = result["matches"][0]
        self.assertEqual(card["id"], "evs-slice-offset-is-not-media-token-count")
        self.assertIn("original slice coordinate", card["lesson"])
        self.assertIn("cipheraxat's existing report", card["avoid_when"])
        self.assertIn("does not construct a model or execute MRV2", card["avoid_when"])
        self.assertIn("No particular interface redesign", card["avoid_when"])
        peer = next(e for e in card["evidence"] if "/pull/62975#" in e["url"])
        self.assertIn("reporter owns", peer["note"])
        self.assertIn("older official CPU binary", peer["note"])
        self.assertIn("does not independently qualify", peer["note"])


if __name__ == "__main__":
    unittest.main()
