import hashlib
import unittest

from scripts.scout_source_window import (
    cited_source_excerpt, first_difference_pair_starts, numbered_source_prefix, source_pair_window,
    source_quote_present, source_window, source_windows,
    trailing_definition_fragment,
)


class DefinitionFragmentPackingTests(unittest.TestCase):
    @staticmethod
    def source(start, end):
        return {
            'url': 'https://raw.githubusercontent.com/a/b/' + 'a' * 40 + '/factory.py',
            'text': '\n'.join(f'{n}: line_{n}' for n in range(start, end + 1)),
            'start_line': start, 'end_line': end, 'total_lines': 12,
            'requested_definition': {'name': 'Factory', 'start_line': 1, 'end_line': 8},
            'requested_definition_complete': False,
        }

    def test_selects_later_partial_read_regardless_of_list_order(self):
        first, tail = self.source(1, 4), self.source(5, 7)
        self.assertIs(trailing_definition_fragment(first, [tail, first]), tail)
        self.assertIs(trailing_definition_fragment(tail, [first, tail]), tail)

    def test_never_bridges_missing_or_overlapping_lines(self):
        first = self.source(1, 4)
        for bounds in [(4, 7), (6, 7)]:
            self.assertIsNone(trailing_definition_fragment(first, [first, self.source(*bounds)]))
        first, tail = self.source(2, 4), self.source(5, 7)
        self.assertIsNone(trailing_definition_fragment(first, [first, tail]))

    def test_different_revision_definition_or_file_does_not_form_a_prefix(self):
        for change in ['revision', 'definition', 'file', 'moving_ref']:
            first, tail = self.source(1, 4), self.source(5, 7)
            if change == 'revision':
                tail['url'] = tail['url'].replace('a' * 40, 'b' * 40)
            elif change == 'definition':
                tail['requested_definition']['name'] = 'OtherFactory'
            elif change == 'file':
                tail['url'] = tail['url'].replace('factory.py', 'other.py')
            else:
                first['url'] = first['url'].replace('a' * 40, 'main')
                tail['url'] = first['url']
            self.assertIsNone(trailing_definition_fragment(first, [first, tail]))

    def test_unknown_complete_or_malformed_source_keeps_ordinary_packing(self):
        for change in ['complete', 'truthy', 'labels', 'bounds']:
            first, tail = self.source(1, 4), self.source(5, 7)
            if change in ['complete', 'truthy']:
                tail['requested_definition_complete'] = True if change == 'complete' else 0
            elif change == 'labels':
                tail['text'] = tail['text'].replace('5: ', '99: ')
            else:
                tail['requested_definition']['end_line'] = True
            self.assertIsNone(trailing_definition_fragment(first, [first, tail]))

    def test_more_fragments_or_an_unrelated_target_do_not_gain_priority(self):
        first, tail = self.source(1, 4), self.source(5, 7)
        self.assertIsNone(trailing_definition_fragment(first, [first, tail, self.source(8, 8)]))
        self.assertIsNone(trailing_definition_fragment(self.source(1, 4), [first, tail]))


class SourcePairWindowTests(unittest.TestCase):
    def test_first_difference_uses_physical_lines_and_clamps_appends(self):
        first_difference = first_difference_pair_starts
        self.assertIsNone(first_difference("a\r\nb\r\n", "a\nb", 1))
        self.assertEqual(first_difference("a\u2028b\nc", "a\u2028b\nchanged", 2),
                         dict(before_start=1, after_start=1, first_difference_line=2))
        self.assertEqual(first_difference("a\nb", "a\nb\nc", 2),
                         dict(before_start=1, after_start=2, first_difference_line=3))
        self.assertEqual(first_difference("a\nb\nc", "a\nb", 1),
                         dict(before_start=3, after_start=2, first_difference_line=3))

    def test_compare_payloads_without_confusing_shifted_coordinates(self):
        equal = source_pair_window("prefix\nvalue = 1\n", "value = 1\n",
                                   before_start=2, after_start=1, line_count=1)
        self.assertEqual(equal["relation"], "IDENTICAL")
        different = source_pair_window("value = 1", "value = 2",
                                       before_start=1, after_start=1, line_count=1)
        self.assertEqual(different["relation"], "DIFFERENT")

    def test_no_partial_pair_or_doubled_delivery_budget(self):
        options = dict(before_start=1, after_start=1)
        self.assertEqual(source_pair_window("a\nb", "a", line_count=2, **options),
                         {"status": "UNAVAILABLE", "side": "after",
                          "error_kind": "INCOMPLETE_PAIR_WINDOW"})
        self.assertEqual(source_pair_window("1234", "5678", line_count=1, max_chars=7, **options),
                         {"status": "UNAVAILABLE", "error_kind": "PAIR_WINDOW_CHAR_BUDGET"})
        with self.assertRaises(ValueError):
            source_pair_window("a", "b", line_count=41, **options)


class CitedSourceExcerptTests(unittest.TestCase):
    def source(self, payloads):
        return dict(text="\n".join(f"{i + 100}: {line}" for i, line in enumerate(payloads)),
                    start_line=100, end_line=99 + len(payloads), total_lines=200)

    def test_numbered_prefix_keeps_identifiers_unicode_and_line_bounds(self):
        source = self.source(["引用 = 'a\u2028b'", "if mode.scales_output:", "    run()"])
        original = dict(source)
        first = source["text"].split("\n")[0]
        for limit in (1, len(first), len(first) + 12):
            with self.subTest(limit=limit):
                self.assertEqual(numbered_source_prefix(source, limit),
                                 dict(text=first, start_line=100, end_line=100))
        self.assertEqual(numbered_source_prefix(source, len(source["text"])),
                         {k: source[k] for k in ("text", "start_line", "end_line")})
        self.assertEqual(source, original)

    def test_numbered_prefix_does_not_guess_unknown_labels_or_budgets(self):
        source = self.source(["first", "last"])
        for changes in ({"start_line": True}, {"end_line": 110},
                        {"text": "100: first\n102: last"}, {"text": "unlabelled"}):
            self.assertIsNone(numbered_source_prefix({**source, **changes}, 10))
        for limit in (0, True, None):
            self.assertIsNone(numbered_source_prefix(source, limit))

    def test_python_cpp_js_tail_quote_keeps_contiguous_current_numbered_lines(self):
        for quote in ("shared.model_type = kind", "*state = next;", "registry.set(key, value);"):
            source = self.source(["context = 1"] * 24 + [quote, "after = 2"])
            original = dict(source)
            result = cited_source_excerpt(source, 120, [quote])
            self.assertIsNotNone(result)
            self.assertIn(quote, result["text"])
            self.assertLessEqual(len(result["text"]), 120)
            self.assertEqual(source, original)
            lines = source["text"].split("\n")
            self.assertEqual(result["text"], "\n".join(
                lines[result["start_line"] - 100:result["end_line"] - 99]))

    def test_visible_missing_ambiguous_and_oversize_quotes_keep_prefix_fallback(self):
        source = self.source(["visible", "repeat"] * 20 + ["tail quote"])
        for quotes in (["visible"], ["absent"], ["repeat"], ["a" * 301], ["tail\nquote"], []):
            self.assertIsNone(cited_source_excerpt(source, 80, quotes))
        source = self.source(["already cited"] + ["context"] * 20)
        self.assertIsNone(cited_source_excerpt(source, 80, ["already cited"]))

    def test_explicit_history_compaction_keeps_an_already_visible_quote(self):
        source = self.source(["already cited"] + ["context"] * 20)
        result = cited_source_excerpt(source, 80, ["already cited"], prefer_prefix=False)
        self.assertIn("100: already cited", result["text"])
        self.assertLessEqual(len(result["text"]), 80)
        self.assertIsNone(cited_source_excerpt(source, 80, ["absent"], prefer_prefix=False))
        for value in (0, None, "false"):
            self.assertIsNone(cited_source_excerpt(source, 80, ["already cited"],
                                                   prefer_prefix=value))

    def test_no_resurrection_or_stitching_and_whole_delivered_line_must_fit(self):
        source = self.source(["head"] * 20 + ["x" * 100 + "needle"])
        self.assertIsNone(cited_source_excerpt(source, 80, ["needle"]))
        source = self.source(["head"] * 20 + ["aaa"])
        self.assertIsNone(cited_source_excerpt(source, 80, ["aa"]))

    def test_bad_number_metadata_never_guesses_or_raises_for_large_labels(self):
        source = self.source(["head"] * 20 + ["needle"])
        for changes in ({"start_line": True}, {"end_line": 200}, {"total_lines": 1},
                        {"text": source["text"].replace("100: ", "101: ", 1)},
                        {"text": "9" * 5000 + ": needle"}, {"text": "unlabelled needle"}):
            self.assertIsNone(cited_source_excerpt({**source, **changes}, 80, ["needle"]))
        self.assertIsNone(cited_source_excerpt(None, 80, ["needle"]))

    def test_unicode_and_intrinsic_numeric_code_are_never_rewritten(self):
        source = self.source(["上下文 = 1"] * 20 + ["42: value,", "suffix"])
        result = cited_source_excerpt(source, 100, ["42: value,"])
        self.assertIn("120: 42: value,", result["text"])
        self.assertNotIn("99: value,", result["text"])
        self.assertLessEqual(len(result["text"]), 100)

    def test_multiline_code_quote_ignores_only_checked_display_labels(self):
        quote = "    launch(input, weight,\n           False, top_k)"
        source = self.source(["context = 1"] * 24 + quote.split("\n") + ["after = 2"])
        original = dict(source)
        self.assertNotIn(quote, source["text"])
        self.assertTrue(source_quote_present(source, quote))
        result = cited_source_excerpt(source, 120, [quote])
        self.assertIsNotNone(result)
        payloads = "\n".join(row.split(": ", 1)[1] for row in result["text"].split("\n"))
        self.assertIn(quote, payloads)
        self.assertLessEqual(len(result["text"]), 120)
        self.assertEqual(source, original)
        lines = source["text"].split("\n")
        self.assertEqual(result["text"], "\n".join(
            lines[result["start_line"] - 100:result["end_line"] - 99]))

    def test_multiline_citations_do_not_repair_stitch_or_disambiguate_code(self):
        source = self.source(["context"] * 20 + ["  first(x,", "        y)", "gap", "tail"])
        for quote in ("first(x,\ny)", "  first(x,\n        tail", "\n  first(x,\n        y)",
                      "  first(x,\n        y)\n", "  first(x,\r\n        y)"):
            with self.subTest(quote=quote):
                self.assertFalse(source_quote_present(source, quote))
                self.assertIsNone(cited_source_excerpt(source, 80, [quote]))
        quote = "  first(x,\n        y)"
        repeated = self.source(["context"] * 20 + quote.split("\n") * 2)
        self.assertFalse(source_quote_present(repeated, quote))
        self.assertIsNone(cited_source_excerpt(repeated, 80, [quote]))
        malformed = dict(source, text=source["text"].replace("121: ", "122: ", 1))
        self.assertFalse(source_quote_present(malformed, quote))

    def test_multiline_whole_line_span_must_fit_and_visible_span_keeps_prefix(self):
        quote = "needle(\n    arg)"
        source = self.source(["head"] * 20 + ["x" * 100 + "needle(", "    arg)"])
        self.assertTrue(source_quote_present(source, quote))
        self.assertIsNone(cited_source_excerpt(source, 80, [quote]))
        visible = self.source(quote.split("\n") + ["context"] * 20)
        self.assertIsNone(cited_source_excerpt(visible, 80, [quote]))

    def test_multiline_numbered_quotes_and_unicode_payload_stay_exact(self):
        source = self.source(["上下文 = 1"] * 20 + ["引用(值,", "    42: 数据)", "suffix"])
        for quote in ("引用(值,\n    42: 数据)", "120: 引用(值,\n121:     42: 数据)"):
            with self.subTest(quote=quote):
                self.assertTrue(source_quote_present(source, quote))
                result = cited_source_excerpt(source, 100, [quote])
                self.assertIsNotNone(result)
                self.assertIn("121:     42: 数据)", result["text"])


class SourceWindowTests(unittest.TestCase):
    def test_ts_cpp_python_literals_are_not_definition_claims(self):
        for declaration in (
            "export function createNpmFailureFacts(",
            "void publish_address(const char* path) {",
            "async def publish_address(path):",
        ):
            text = "// context\n" + declaration + "\nbody\n"
            result = source_window(text, anchor=declaration)
            self.assertEqual(result["status"], "ACQUIRED")
            self.assertEqual(result["start_line"], 2)
            self.assertEqual(
                result["source_sha256"], hashlib.sha256(text.encode()).hexdigest()
            )
            self.assertEqual(result["text"], declaration + "\nbody")

    def test_missing_ambiguous_and_overlapping_literals_fail_without_fallback(self):
        for text, anchor, error in (
            ("hello", "world", "ANCHOR_NOT_FOUND"),
            ("foo foo", "foo", "AMBIGUOUS_ANCHOR"),
            ("foo\nfoo", "foo", "AMBIGUOUS_ANCHOR"),
            ("aaa", "aa", "AMBIGUOUS_ANCHOR"),
        ):
            self.assertEqual(source_window(text, anchor=anchor)["error_kind"], error)

    def test_literal_not_regex_and_comment_match_is_only_text(self):
        result = source_window("// a.*[x]\nrun();", anchor="a.*[x]")
        self.assertEqual(result["start_line"], 1)
        self.assertEqual(result["selector"], "literal")

    def test_crlf_cr_unicode_and_sha_preserve_original_bytes(self):
        text = "one\r\ntwo\r判断 = '\u2028';\r\nlast\n"
        result = source_window(text, anchor="判断")
        self.assertEqual(result["start_line"], 3)
        self.assertEqual(result["end_line"], 4)
        self.assertEqual(
            result["source_sha256"], hashlib.sha256(text.encode()).hexdigest()
        )
        self.assertIn("\u2028", result["text"])

    def test_exact_line_limits_and_end_of_source(self):
        text = "a\nbb\nccc\ndddd\n"
        result = source_window(text, start_line=2, max_chars=6)
        self.assertEqual(result["text"], "bb\nccc")
        self.assertTrue(result["truncated"])
        result = source_window(text, start_line=4, max_lines=1)
        self.assertFalse(result["truncated"])
        self.assertEqual(
            source_window(text, start_line=5)["error_kind"], "WINDOW_BEYOND_SOURCE"
        )
        self.assertEqual(
            source_window("", start_line=1)["error_kind"], "WINDOW_BEYOND_SOURCE"
        )

    def test_first_line_cannot_hide_anchor_by_clipping(self):
        result = source_window("long declaration", anchor="declaration", max_chars=5)
        self.assertEqual(result["error_kind"], "FIRST_LINE_EXCEEDS_CHAR_BUDGET")
        self.assertNotIn("text", result)

    def test_invalid_selectors_and_sources(self):
        for kwargs in (
            {},
            {"start_line": 1, "anchor": "a"},
            {"start_line": True},
            {"start_line": 0},
            {"anchor": " "},
            {"anchor": "a\nb"},
            {"anchor": "a" * 513},
        ):
            self.assertEqual(source_window("a", **kwargs)["status"], "FAILED")
        for text in (None, "\ud800", "x" * 1_000_001, "判断" * 200000):
            self.assertEqual(source_window(text, start_line=1)["status"], "FAILED")
        for kwargs in ({"max_lines": True}, {"max_lines": 81}, {"max_chars": 10001}):
            with self.assertRaises(ValueError):
                source_window("a", start_line=1, **kwargs)

    def test_split_ranges_reach_caller_and_callee_without_increasing_budget(self):
        lines = [f"line {i}" for i in range(1, 401)]
        lines[19] = "def callee():"
        lines[319] = "    return callee()"
        text = "\n".join(lines)
        result = source_windows(text, [
            {"start_line": 1, "line_count": 40},
            {"start_line": 301, "line_count": 40},
        ])
        self.assertEqual(result["status"], "ACQUIRED")
        self.assertEqual(result["selected_lines"], 80)
        self.assertLessEqual(result["selected_chars"], 4500)
        self.assertIn("def callee():", result["windows"][0]["text"])
        self.assertIn("return callee()", result["windows"][1]["text"])
        self.assertNotIn("return callee()", source_window(text, start_line=1)["text"])

    def test_set_preserves_order_exact_bounds_unicode_and_raw_digest(self):
        text = "a\r\n判断\r\n\r\nlast\n"
        result = source_windows(text, [
            {"start_line": 4, "line_count": 1},
            {"start_line": 2, "line_count": 2},
        ], max_chars=8)
        self.assertEqual(result["status"], "ACQUIRED")
        self.assertEqual(result["selected_chars"], 8)
        self.assertEqual(result["selected_lines"], 3)
        self.assertEqual([w["start_line"] for w in result["windows"]], [4, 2])
        self.assertEqual(result["source_sha256"], hashlib.sha256(text.encode()).hexdigest())
        self.assertEqual(result["windows"][1]["text"], "判断\n")

    def test_shared_character_budget_includes_between_range_separator(self):
        ranges = [{"start_line": 1, "line_count": 1},
                  {"start_line": 3, "line_count": 1}]
        result = source_windows("ab\nskip\ncd", ranges, max_chars=4)
        self.assertEqual(result, {"status": "FAILED",
                                 "error_kind": "SHARED_CHAR_BUDGET_EXCEEDED",
                                 "failed_range": 1})
        self.assertEqual(source_windows("ab\nskip\ncd", ranges, max_chars=5)["selected_chars"], 5)
        self.assertEqual(source_windows("a\nskip\n\n", ranges, max_chars=2)["selected_chars"], 2)

    def test_set_failure_never_exposes_an_earlier_successful_range(self):
        ranges = [{"start_line": 1, "line_count": 1},
                  {"start_line": 3, "line_count": 2}]
        for text, error in (("a\nb\nc", "INCOMPLETE_REQUESTED_RANGE"),
                            ("a\nb", "WINDOW_BEYOND_SOURCE"),
                            ("a\nb\nvery long", "FIRST_LINE_EXCEEDS_CHAR_BUDGET")):
            result = source_windows(text, ranges, max_chars=3)
            self.assertEqual(result["error_kind"], error)
            self.assertNotIn("windows", result)
            self.assertNotIn("text", result)
        self.assertEqual(source_windows(None, ranges)["error_kind"], "INVALID_SOURCE")
        clipped = source_windows("a\nbb\ncc", [
            {"start_line": 1, "line_count": 3},
        ], max_chars=4)
        self.assertEqual(clipped["error_kind"], "INCOMPLETE_REQUESTED_RANGE")
        self.assertNotIn("windows", clipped)

    def test_range_validation_rejects_overlap_and_per_range_budget_inflation(self):
        for ranges in ([], [None], [{"start_line": True, "line_count": 1}],
                       [{"start_line": 0, "line_count": 1}],
                       [{"start_line": 1, "line_count": False}],
                       [{"start_line": 1, "line_count": 1, "extra": 2}],
                       [{"start_line": 1, "line_count": 41},
                        {"start_line": 100, "line_count": 40}],
                       [{"start_line": 2, "line_count": 2},
                        {"start_line": 1, "line_count": 2}],
                       [{"start_line": 1, "line_count": 1}] * 9):
            with self.subTest(ranges=ranges), self.assertRaises(ValueError):
                source_windows("a", ranges)
        ranges = [{"start_line": 1, "line_count": 1}]
        for kwargs in ({"max_lines": True}, {"max_lines": 81},
                       {"max_chars": 0}, {"max_chars": 10001}):
            with self.assertRaises(ValueError):
                source_windows("a", ranges, **kwargs)


if __name__ == "__main__":
    unittest.main()
