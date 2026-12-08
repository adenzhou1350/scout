"""Numerical boundary advice is retrievable without declaring an API defect."""

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from scout_lesson_context import MAX_CARD_BYTES, fit_lesson_context, lesson_suggestions


class NumericalContractLessonTests(unittest.TestCase):
    def test_model_oracle_warning_is_retrieved_by_actual_helper_and_caller(self):
        prefix = (
            "https://github.com/vllm-project/vllm/blob/"
            "0e3c8dbdae9d55149b0fba4e6c1014b4b08c9c73/"
        )
        for path in (
            "tests/models/utils.py#L128-L327",
            "tests/quantization/test_compressed_tensors.py",
            "vllm/model_executor/layers/quantization/compressed_tensors/"
            "compressed_tensors_embedding.py",
        ):
            with self.subTest(path=path):
                result = lesson_suggestions(
                    "packed embedding model validation", source_urls=[prefix + path]
                )
                self.assertTrue(result["source_path_match"])
                self.assertEqual(
                    [card["id"] for card in result["matches"]],
                    ["model-comparator-contract-before-numerical-claims"],
                )
                self.assertEqual(result["status"], "ADVISORY_MATCH")
                self.assertLessEqual(
                    len(json.dumps(result["matches"][0], ensure_ascii=False).encode()),
                    4096,
                )

    def test_model_oracle_card_fits_without_replacing_primary_source(self):
        url = (
            "https://github.com/vllm-project/vllm/blob/"
            "0e3c8dbdae9d55149b0fba4e6c1014b4b08c9c73/tests/models/utils.py#L128-L327"
        )
        primary = {"source": {"url": url, "code": "actual pinned comparator"}}
        advice = lesson_suggestions("numerical model comparison", source_urls=[url])
        packet = dict(primary, lesson_suggestions=advice)
        size = len(json.dumps(packet, ensure_ascii=False, sort_keys=True).encode())
        fit_lesson_context(packet, size)
        self.assertEqual(packet["source"], primary["source"])
        self.assertEqual(packet["lesson_suggestions"], advice)
        fit_lesson_context(packet, size - 1)
        self.assertEqual(packet, primary)

    def test_optional_scale_counterexample_retains_contract_and_scope(self):
        # Shared numerical words do not uniquely identify one card as the
        # library grows. Exercise the source-scoped contract used by intake.
        result = lesson_suggestions(
            "score_scale zero divisor numerical semantics",
            source_urls=[
                (
                    "https://github.com/sgl-project/sglang/blob/"
                    "dcf4e182839c2df77f6eaf2c3303b80bcf982bff/"
                    "python/sglang/srt/layers/attention/qsa/mqa.py"
                )
            ],
        )
        self.assertEqual(result["status"], "ADVISORY_MATCH")
        lesson = next(
            card
            for card in result["matches"]
            if card["id"] == "precision-reference-contract"
        )
        self.assertLessEqual(
            len(json.dumps(lesson, ensure_ascii=False).encode()), MAX_CARD_BYTES
        )
        self.assertEqual(lesson["status"], "hypothesis")
        self.assertIn("multiplier or divisor", lesson["avoid_when"])
        self.assertIn("NaN/Inf", lesson["avoid_when"])
        self.assertIn("documented zero-input or wrapper-equivalence contract", lesson["avoid_when"])
        self.assertIn("default-only callers and passing characterization tests", lesson["avoid_when"])
        self.assertIn("do not prove all external uses safe", lesson["avoid_when"])
        self.assertTrue(any("/qsa/mqa.py" in e["url"] for e in lesson["evidence"]))
        self.assertTrue(
            any("/qsa/qsa_indexer.py" in e["url"] for e in lesson["evidence"])
        )
        self.assertTrue(
            any("not native/GPU validation" in e["note"] for e in lesson["evidence"])
        )


if __name__ == "__main__":
    unittest.main()
