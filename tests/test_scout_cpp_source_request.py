"""Lexical request routing; no C++ parsing, compilation, network or model."""
import copy
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import kimi_scout as scout
import kimi_scout_research as research
from kimi_scout_context import PublicContext
from scout_requested_definition import requested_code_search_symbols

REVISION = "a" * 40
NAME = "convert_weight_packed_scale_zp"
# Real exposed AWQ request: its native contract was missing, not its Python wrapper.
REQUEST = (
    "请求 C++ convert_weight_packed_scale_zp 的 AWQ 分支实现/契约，确认解包是否同 GPTQ 加 1。"
    "最小 CPU fake 回归计划仍须先证实受支持调用路径。"
)


class CppSourceRequestTests(unittest.TestCase):
    def test_explicit_native_source_language_preserves_literal_case(self):
        for request in (
            REQUEST,
            "读取 C++ `ConvertWeights` 的实现。",
            "查看 C++ convert_weights 的源码",
            "Request C++ implementation of convert_weights.",
            "Inspect the C++ source of `ConvertWeights`",
            "Show C++ definition of convert_weights; keep the scope bounded.",
        ):
            with self.subTest(request=request):
                expected = NAME if request == REQUEST else (
                    "ConvertWeights" if "ConvertWeights" in request else "convert_weights"
                )
                self.assertEqual(requested_code_search_symbols(request), [expected])

    def test_mentions_ambiguous_targets_and_query_syntax_do_not_become_requests(self):
        for request in (
            "The C++ implementation of convert_weights may differ.",
            "请考虑请求 C++ convert_weights 的实现。",
            "Request C++ implementation of owner::convert_weights",
            "Request C++ implementation of owner.convert_weights",
            "Request C++ implementation of https://example.org",
            "Request C++ source of convert_weights and other_weights",
            "请求 C++ convert_weights 或 other_weights 的实现",
            "请求 C++ convert_weights 的实现以及 other_weights",
            "Request C++ source of convert_weights. Read C++ source of other_weights.",
            "请求 C++ convert_weights 的实现。读取 C++ other_weights 的源码。",
            "Request C++ source of " + "a" * 129,
            "Request C++ source of conv*weights",
            "Request C++ source of conv\x00weights",
            "x" * 2000 + " Request C++ source of convert_weights",
        ):
            with self.subTest(request=request):
                self.assertEqual(requested_code_search_symbols(request), [])

    def test_explicit_dsl_including_a_malformed_marker_keeps_priority(self):
        self.assertEqual(requested_code_search_symbols(
            "Request C++ source of convert_weights; definition(other_target)"
        ), ["other_target"])
        self.assertEqual(requested_code_search_symbols(
            "请求 C++ convert_weights 的实现；definition("
        ), [])
        self.assertEqual(requested_code_search_symbols(
            "Request C++ source of convert_weights; references(first_name) references(second_name)"
        ), ["first_name", "second_name"])

    def test_cpp_preference_reuses_same_five_hints_without_claiming_a_definition(self):
        paths = ["src/cpu_ops.py", "csrc/decl.h", "csrc/bindings.cpp",
                 "csrc/impl.cpp", "src/linear.py"]
        snapshot = {"commit": REVISION, "files": paths}
        response = {"items": [{"path": path, "repository": {
            "full_name": "owner/project", "private": False,
        }} for path in paths]}
        with tempfile.TemporaryDirectory() as directory:
            reader = PublicContext(Path(directory))
            with (
                patch.object(reader, "_public"),
                patch.object(reader, "_json", return_value=response) as query,
            ):
                self.assertEqual(reader.code_search_paths(
                    "owner/project", snapshot, NAME, deprioritize=[paths[0]]
                ), paths[1:3])
                self.assertEqual(reader.code_search_paths(
                    "owner/project", snapshot, NAME, deprioritize=[paths[0]],
                    prefer_native_source=True,
                ), paths[2:4])
                self.assertEqual(query.call_count, 1)
                # No extra query when an immutable tree only retains headers.
                only_header = {"commit": REVISION, "files": paths[:2]}
                self.assertEqual(reader.code_search_paths(
                    "owner/project", only_header, NAME, prefer_native_source=True,
                ), [paths[1], paths[0]])
                self.assertEqual(query.call_count, 1)
                for invalid in (None, 1, "true"):
                    with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                        reader.code_search_paths("owner/project", snapshot, NAME,
                                                 prefer_native_source=invalid)

    def test_real_reader_followup_uses_one_search_and_pinned_bounded_native_window(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scout.initialize(root)
            wrapper = "src/cpu_ops.py"
            native = "csrc/native.cpp"
            texts = {
                wrapper: "def convert_weight_packed_scale_zp(value):\n    return value\n",
                native: "// ordinary prefix\n" * 210 + (
                    "int convert_weight_packed_scale_zp(int value) {\n"
                    "  return value + 1;\n}\n"
                ),
            }
            snapshot = {"commit": REVISION, "files": list(texts), "blobs": {
                path: hashlib.sha1(b"blob " + str(len(text.encode())).encode()
                                  + b"\0" + text.encode()).hexdigest()
                for path, text in texts.items()
            }}
            reader = PublicContext(root)
            for path, text in texts.items():
                scout.write_json(reader._cache_path("raw", ["owner/project", REVISION, path]), {
                    "url": f"https://raw.githubusercontent.com/owner/project/{REVISION}/{path}",
                    "text": text,
                })
            spec = {"repo": "owner/project", "source_prefixes": ["src/"],
                    "question": "Check CPU quantization callers.",
                    "followup_source_scope": True, "followup_code_search": True}
            config = root / "config.json"
            config.write_text(json.dumps({"objective": "Evidence", "queue_target": 4,
                                          "repos": [spec]}))
            with (
                patch.object(reader, "snapshot", return_value=copy.deepcopy(snapshot)),
                patch.object(reader, "_read", side_effect=AssertionError("offline only")),
                patch.object(reader, "duplicate_sources", return_value=[]),
                patch.object(reader, "observed_repository_settings", return_value=None),
                patch.object(reader, "code_search_paths", return_value=[native]) as lookup,
            ):
                producer = research.ResearchProducer(root, config, context=reader)
                primary = reader.source("owner/project", REVISION, wrapper, start=1)
                self.assertTrue(producer.emit("root", spec, [primary], "source_audit", source_ref=REVISION))
                analysis = {"decision": "needs_context", "title": "Native contract missing",
                            "hypothesis": "Check the native zero-point convention.",
                            "next_check": REQUEST, "evidence": []}
                with scout.connect(root) as db:
                    parent = dict(db.execute("SELECT * FROM jobs").fetchone())
                    db.execute("UPDATE jobs SET state='NEEDS_CONTEXT',result=? WHERE id=?",
                               (json.dumps({"analysis": analysis}), parent["id"]))
                progress = {}
                with patch.object(producer, "stopped", return_value=False):
                    self.assertTrue(producer.followup(spec, progress))
                self.assertEqual(lookup.call_count, 1)
                self.assertEqual(lookup.call_args.args[:3], ("owner/project", snapshot, NAME))
                self.assertIs(lookup.call_args.kwargs["prefer_native_source"], True)
                self.assertEqual(progress["code_search_requests"], 1)
                with scout.connect(root) as db:
                    rows = [dict(row) for row in db.execute("SELECT * FROM jobs ORDER BY created")]
                self.assertEqual(len(rows), 2)
                child = json.loads(rows[1]["packet"])
                selected = [s for s in child["sources"] if s["url"].endswith("/" + native)]
                self.assertEqual(len(selected), 1)
                source = selected[0]
                self.assertIn("return value + 1;", source["text"])
                self.assertEqual(source["url"],
                                 f"https://raw.githubusercontent.com/owner/project/{REVISION}/{native}")
                cached = reader.cached_source_text("owner/project", REVISION, native).encode()
                self.assertEqual(hashlib.sha1(b"blob " + str(len(cached)).encode()
                                             + b"\0" + cached).hexdigest(),
                                 snapshot["blobs"][native])
                self.assertLessEqual(len(source["text"].splitlines()), 80)
                self.assertTrue(source["exact_hint_matched"])
                self.assertNotIn("requested_definition", source)
                self.assertNotIn("requested_definition_complete", source)
                self.assertEqual(rows[0]["state"], "NEEDS_CONTEXT")
                self.assertEqual(rows[1]["state"], "PENDING")
                self.assertEqual(spec["source_prefixes"], ["src/"])


if __name__ == "__main__":
    unittest.main()
