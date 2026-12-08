"""A common base filename is not a cross-component test association."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import kimi_scout_research as research


class BaseCompanionContextTests(unittest.TestCase):
    def test_observed_quantization_base_does_not_select_media_test(self):
        source = "vllm/model_executor/layers/quantization/online/base.py"
        unrelated = "tests/multimodal/media/test_base.py"
        for changed in ((), (unrelated,)):
            self.assertEqual(research.companion_source_paths(
                source, [source, unrelated], changed_paths=changed,
            ), ([], None))

    def test_same_component_test_remains_a_path_hint(self):
        source = "src/pkg/online/base.py"
        related = "tests/online/test_base.py"
        unrelated = "tests/media/test_base.py"
        for files in ([unrelated, related], [related, unrelated]):
            self.assertEqual(research.companion_source_paths(source, files),
                             ([related], None))

    def test_matching_component_in_foreign_workspace_is_not_a_companion(self):
        source = "apps/worker/src/pkg/online/base.py"
        foreign = "apps/another/tests/online/test_base.py"
        self.assertEqual(research.companion_source_paths(source, [foreign]),
                         ([], None))

    def test_flat_base_module_keeps_its_observed_test(self):
        for source, extra in (("base.py", []), ("src/base.py", []),
                              ("pkg/base.py", ["pkg/__init__.py"])):
            with self.subTest(source=source):
                self.assertEqual(research.companion_source_paths(
                    source, [*extra, "tests/test_base.py"]),
                    (["tests/test_base.py"], None))

    def test_followup_does_not_spend_a_read_on_the_wrong_component(self):
        source = "vllm/model_executor/layers/quantization/online/base.py"
        packet = {"repo": "a/b", "sources": [{
            "url": f"https://raw.githubusercontent.com/a/b/{'a' * 40}/{source}",
            "text": "1: TABLE = {}",
        }]}
        snapshot = {"commit": "a" * 40,
                    "files": [source, "tests/multimodal/media/test_base.py"]}
        self.assertIsNone(research.followup_test_request(
            packet, snapshot, {"next_check": f"references(TABLE) in {source}"},
        ))

    def test_basename_only_match_does_not_move_a_lexical_read_to_another_base(self):
        source = "vllm/model_executor/layers/quantization/online/base.py"
        unrelated = "vllm/assets/base.py"
        snapshot = {"files": [source, unrelated]}
        self.assertEqual(research.relevant_paths(
            snapshot, f"references(TABLE) in {source}",
        ), [source])
        # An explicit observed target or literal import remains eligible.
        self.assertEqual(research.relevant_paths(snapshot, unrelated), [unrelated])
        self.assertEqual(research.relevant_paths(
            snapshot, "from vllm.assets.base import Asset",
        ), [unrelated])


if __name__ == "__main__":
    unittest.main()
