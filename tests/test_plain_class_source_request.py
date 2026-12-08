"""Literal request grammar, not arbitrary prose or receiver resolution."""

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from scout_requested_definition import (
    plain_qualified_definition_request, requested_code_search_symbols,
    single_qualified_definition_target,
)


class PlainQualifiedDefinitionTests(unittest.TestCase):
    def test_leading_request_keeps_literal_target_and_explanation(self):
        for request in (
            "读取 FusedMoEKernel.apply_monolithic 的定义，以及非 None 调用方。",
            "查看`FusedMoEKernel.apply_monolithic`定义；保持参数。",
            "Read FusedMoEKernel.apply_monolithic definition; check callers.",
            "Inspect `FusedMoEKernel.apply_monolithic` definition",
        ):
            with self.subTest(request=request):
                translated = plain_qualified_definition_request(request)
                self.assertEqual(single_qualified_definition_target(translated),
                                 "FusedMoEKernel.apply_monolithic")
                self.assertEqual(requested_code_search_symbols(translated), ["FusedMoEKernel"])

    def test_unqualified_ambiguous_incidental_and_malformed_requests_keep_old_route(self):
        for request in (
            "Maybe FusedMoEKernel.apply_monolithic is relevant",
            "不要读取 FusedMoEKernel.apply_monolithic 的定义",
            "Read receiver.apply_monolithic definition",
            "Read module.FusedMoEKernel.apply_monolithic definition",
            "Read FusedMoEKernel.apply_monolithic.more definition",
            "Read FusedMoEKernel.apply_monolithic definition; inspect OtherKernel.apply",
            "Read `FusedMoEKernel.apply_monolithic definition",
            "Read FusedMoEKernel.apply_monolithic` definition",
            "读取 FusedMoEKernel.apply_monolithic 的定义；references()",
            "Read FusedMoEKernel.apply_monolithic definition; definition(other)",
            "Read https://foreign.invalid/FusedMoEKernel.apply_monolithic definition",
            "Read FusedMoEKernel definition",
            "x" * 2000 + "Read FusedMoEKernel.apply_monolithic definition",
            None,
        ):
            with self.subTest(request=request):
                self.assertIsNone(plain_qualified_definition_request(request))

    def test_single_definition_does_not_choose_between_explicit_targets(self):
        for request in (
            "definition(Kernel.apply) references(other)",
            "definition(Kernel.apply) definition(Other.apply)",
            "definition(Kernel.apply repo:other/repo)",
            "definition(Kernel.apply.more)",
            "definition(receiver.apply)",
            "definition(Kernel)",
            None,
        ):
            with self.subTest(request=request):
                self.assertIsNone(single_qualified_definition_target(request))


class PlainClassSourceRequestTests(unittest.TestCase):
    def test_explicit_leading_request_preserves_exact_ascii_class_name(self):
        for request in (
            "请求 Hermes2ProToolParser 源码及现有测试；请维护者确认契约。",
            "请求Hermes2ProToolParser源码",
            "读取 `Hermes2ProToolParser` 定义",
            "补充 Hermes2ProToolParser 源码；查看 Hermes2ProToolParser 定义",
            "Request Hermes2ProToolParser source and relevant tests",
            "Inspect `Hermes2ProToolParser` source before executing anything",
            "Read Hermes2ProToolParser definition",
            "Show `Hermes2ProToolParser` definition",
        ):
            with self.subTest(request=request):
                self.assertEqual(requested_code_search_symbols(request), ["Hermes2ProToolParser"])

    def test_ambiguity_malformed_requests_and_incidental_prose_abstain(self):
        for request in (
            "Hermes2ProToolParser might be relevant",
            "报告提到 Hermes2ProToolParser；请确认契约",
            "不要请求 Hermes2ProToolParser 源码",
            "Do not Inspect Hermes2ProToolParser source",
            "请求 OtherParser 源码；查看 Hermes2ProToolParser 定义",
            "Inspect OtherParser source; Read Hermes2ProToolParser source",
            "请求 module.Hermes2ProToolParser 源码",
            "请求 Hermes2ProToolParser.extract_tool_calls 源码",
            "请求 `Hermes2ProToolParser 源码",
            "请求 Hermes2ProToolParser` 源码",
            "请求 HERMES 源码",
            "请求 Parser/path 源码",
            "请求 https://other.invalid/Parser 源码",
            "请求 Hermes2ProToolParser 源码; definition(missing, other)",
            "请求 Hermes2ProToolParser 源码; references()",
            "请求\nHermes2ProToolParser 源码",
            "Show Hermes2ProToolParser sourceish",
        ):
            with self.subTest(request=request):
                self.assertEqual(requested_code_search_symbols(request), [])

    def test_existing_dsl_precedes_the_new_literal_hint(self):
        self.assertEqual(
            requested_code_search_symbols(
                "请求 Hermes2ProToolParser 源码; definition(OtherParser.parse)"
            ),
            ["OtherParser"],
        )
        self.assertEqual(requested_code_search_symbols("definition(first) references(second)"),
                         ["first", "second"])


if __name__ == "__main__":
    unittest.main()
