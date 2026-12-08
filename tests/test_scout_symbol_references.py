"""Offline cached C-family/Python references and follow-up packet tests."""

import ast
import hashlib
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import kimi_scout as scout
import kimi_scout_context as context
import kimi_scout_research as research
import scout_symbol_references as symbol_references
from scout_symbol_references import (
    _python_literal_assignments,
    definition_only_reference_path,
    reference_requests,
)

REPO, COMMIT, PATH = "a/b", "a" * 40, "src/kernel.cu"
URL = f"https://raw.githubusercontent.com/{REPO}/{COMMIT}/{PATH}"


class ReferenceTests(unittest.TestCase):
    def setUp(self):
        self.raw = (
            "#error Do not compile or execute this source\n"
            '#define target 31744\n// target\nconst char* s = "target";\n'
            + "\n" * 200
            + "void producer() { write(target); }\n"
            + "\n" * 200
            + "void consumer() { read(target); }\n"
        )
        self.packet = {
            "repo": REPO,
            "sources": [
                {
                    "url": URL,
                    "text": "2: #define target 31744",
                    "start_line": 1,
                    "end_line": 50,
                }
            ],
        }
        self.snapshot = {"commit": COMMIT, "files": [PATH]}
        self.cache = Mock(side_effect=lambda *args: self.raw)

    def requests(self, request="Inspect references(target)", **kwargs):
        return reference_requests(
            self.packet, self.snapshot, {"next_check": request}, self.cache, **kwargs
        )

    def test_selects_first_and_last_unseen_code_hits_not_comments_or_defines(self):
        result = self.requests()
        self.assertEqual([r["start"] for r in result], [197, 398])
        self.assertEqual([r["max_lines"] for r in result], [80, 80])
        self.cache.assert_called_once_with(REPO, COMMIT, PATH)

    def test_snapshot_blob_rejects_stale_same_url_reference_body(self):
        body = self.raw.encode("utf-8")
        self.snapshot["blobs"] = {
            PATH: hashlib.sha1(b"blob " + str(len(body)).encode() + b"\0" + body).hexdigest()
        }
        self.assertEqual([r["start"] for r in self.requests()], [197, 398])
        self.raw = "\n" * 70 + self.raw
        self.assertEqual(self.requests(), [])

    def test_old_excerpt_only_routes_a_blob_verified_current_reference(self):
        old = "b" * 40
        self.packet["sources"][0].update(
            url=URL.replace(COMMIT, old), start_line=1, end_line=1000,
        )
        body = self.raw.encode("utf-8")
        self.snapshot["blobs"] = {
            PATH: hashlib.sha1(b"blob " + str(len(body)).encode() + b"\0" + body).hexdigest()
        }
        result = self.requests(f"references(target) in {PATH}")
        # Old revision ranges cannot suppress unseen current source, even when
        # they purport to cover the entire file. No historical cache is read.
        self.assertEqual([r["start"] for r in result], [197, 398])
        self.cache.assert_called_once_with(REPO, COMMIT, PATH)
        self.assertEqual(self.packet["sources"][0]["url"], URL.replace(COMMIT, old))

    def test_old_excerpt_needs_current_blob_and_cannot_redirect_the_cache(self):
        self.packet["sources"][0]["url"] = URL.replace(COMMIT, "b" * 40)
        for blobs in (None, {}, {PATH: "0" * 40}):
            with self.subTest(blobs=blobs):
                self.snapshot["blobs"] = blobs
                self.assertEqual(self.requests(f"references(target) in {PATH}"), [])
        body = self.raw.encode("utf-8")
        self.snapshot["blobs"] = {
            PATH: hashlib.sha1(b"blob " + str(len(body)).encode() + b"\0" + body).hexdigest()
        }
        for url in (
            URL.replace(COMMIT, "b" * 40).replace("raw.githubusercontent.com", "example.com"),
            URL.replace(COMMIT, "b" * 40) + "?ref=other",
            URL.replace(COMMIT, "b" * 40) + "#fragment",
        ):
            with self.subTest(url=url):
                self.packet["sources"][0]["url"] = url
                self.assertEqual(self.requests(f"references(target) in {PATH}"), [])

    def test_unicode_prose_accepts_reference_marker_not_ascii_identifier_suffix(self):
        self.assertEqual(self.requests("请求references(target)"), self.requests("references(target)"))
        self.assertEqual(self.requests("myreferences(target)"), [])
        self.assertEqual(self.requests("_references(target)"), [])

    def test_nearby_hits_need_only_one_window(self):
        self.raw = "\n" * 100 + "void f(){ target(); target(); }\n"
        self.assertEqual(len(self.requests()), 1)

    def test_existing_complete_ranges_and_macro_only_abstain(self):
        self.packet["sources"][0].update(start_line=1, end_line=1000)
        self.assertEqual(self.requests(), [])
        self.packet["sources"][0].update(end_line=1)
        self.raw = (
            '#define X(a) \\\n    target(a)\n// target\nconst char* msg = "target";\n'
        )
        self.assertEqual(self.requests(), [])

    def test_explicit_syntax_and_small_budget_only(self):
        for request in (
            "Inspect target",
            "references(url/target)",
            "references(a) references(b) references(c)",
            None,
        ):
            self.assertEqual(self.requests(request), [])
        self.assertEqual(len(self.requests(limit=1)), 1)
        for limit in (0, 3, True):
            with self.assertRaises(ValueError):
                self.requests(limit=limit)

    def test_raw_strings_unterminated_comment_oversize_missing_cache_abstain(self):
        for raw in (
            'R"(target)"; target();',
            "/* target",
            "x" * 1_000_001,
            None,
            "target\x00",
        ):
            self.raw = raw
            self.assertEqual(self.requests(), [])

    def test_revision_path_and_language_do_not_create_fetch_targets(self):
        for url in (
            URL.replace(COMMIT, "b" * 40),
            URL + "?x=1",
            URL.replace("src/kernel.cu", "src/../kernel.cu"),
            URL.replace("src/kernel.cu", "src/kernel.ts"),
            URL.replace("raw.githubusercontent.com", "evil.example"),
        ):
            self.packet["sources"][0]["url"] = url
            self.cache.reset_mock()
            self.assertEqual(self.requests(), [])
            self.cache.assert_not_called()

    def python_source(self, raw):
        self.path = "src/kernel.py"
        self.packet["sources"][0]["url"] = URL.replace(PATH, self.path)
        self.snapshot["files"] = [self.path]
        self.raw = raw

    def test_attribute_bookend_stores_leave_a_slot_for_the_first_read(self):
        self.python_source(
            "class Layer:\n    def initialize(self):\n        self.cache = []\n"
            + "\n" * 100
            + "    def lookup(self):\n        if not self.cache:\n            return None\n"
            + "        return self.cache[0]\n"
            + "\n" * 100
            + "    def destroy(self):\n        self.cache = []\n"
        )
        self.packet["sources"][0].update(start_line=1, end_line=1, text="1: class Layer:")
        selected = self.requests("references(cache) in src/kernel.py")
        windows = ["\n".join(self.raw.splitlines()[r["start"]-1:r["start"]-1+r["max_lines"]])
                   for r in selected]
        self.assertEqual(len(selected), 2)
        self.assertIn("def initialize", windows[0])
        self.assertIn("def lookup", windows[1])
        self.assertIn("return None", windows[1])
        self.assertNotIn("def destroy", windows[1])

    def test_a_last_attribute_read_write_is_not_treated_as_cleanup_only(self):
        for statement in ("self.cache = transform(self.cache)", "self.cache += [item]"):
            with self.subTest(statement=statement):
                self.python_source(
                    "class Layer:\n    def initialize(self):\n        self.cache = []\n"
                    + "\n" * 100
                    + "    def lookup(self):\n        return self.cache[0]\n"
                    + "\n" * 100
                    + f"    def update(self):\n        {statement}\n"
                )
                self.packet["sources"][0].update(start_line=1, end_line=1, text="1: class Layer:")
                selected = self.requests("references(cache) in src/kernel.py")
                self.assertEqual(len(selected), 2)
                last = selected[-1]
                text = "\n".join(self.raw.splitlines()[last["start"]-1:last["start"]-1+last["max_lines"]])
                self.assertIn("def update", text)
                self.assertNotIn("def lookup", text)

    def javascript_source(self, raw, extension="ts"):
        self.path = "src/kernel." + extension
        self.packet["sources"][0]["url"] = URL.replace(PATH, self.path)
        self.snapshot["files"] = [self.path]
        self.raw = raw

    def test_definition_only_class_is_a_cross_file_hint_not_execution(self):
        self.python_source('raise AssertionError("do not execute")\nclass Factory:\n    pass\n')
        request = {"next_check": "Inspect references(Factory) in kernel.py"}
        self.assertEqual(definition_only_reference_path(
            self.packet, self.snapshot, request, self.cache), self.path)
        self.assertEqual(self.requests(request["next_check"]), [])

    def test_definition_only_hint_abstains_on_uses_bindings_and_bad_cache(self):
        request = {"next_check": "references(Factory) in kernel.py"}
        original = 'class Factory:\n    """Factory is a declaration, not a use."""\n'
        for extra in ('instance = Factory()\n', 'alias = Factory\n',
                      'getattr(other, "Factory")\n', 'other.Factory\n',
                      'Factory = other\n', 'del Factory\n',
                      'from other import Factory\n', 'from other import *\n',
                      'def f(Factory): pass\n', 'class Factory: pass\n',
                      'try: pass\nexcept Exception as Factory: pass\n',
                      'match value:\n    case Factory: pass\n'):
            with self.subTest(extra=extra):
                self.python_source(original+extra)
                self.assertIsNone(definition_only_reference_path(
                    self.packet, self.snapshot, request, self.cache))
        for raw in ('class Broken(:', '@decorate\nclass Factory: pass\n',
                    'def Factory(): pass\n', None, 'x' * 1_000_001, 'bad\x00'):
            with self.subTest(raw=str(raw)[:40]):
                self.python_source(raw)
                self.assertIsNone(definition_only_reference_path(
                    self.packet, self.snapshot, request, self.cache))

    def test_definition_only_hint_keeps_exact_observed_scope(self):
        self.python_source('class Factory: pass\n')
        for request in ('definition(Factory)', 'references(Factory.method)',
                        'references(Factory) definition(Other)', 'references(factory)',
                        'references(Factory) references(Other)', None):
            with self.subTest(request=request):
                self.assertIsNone(definition_only_reference_path(
                    self.packet, self.snapshot, {"next_check": request}, self.cache))
        valid = {"next_check": "references(Factory) in kernel.py"}
        self.cache.reset_mock()
        for snapshot in ({**self.snapshot, 'commit': 'b' * 40},
                         {**self.snapshot, 'files': []}):
            self.assertIsNone(definition_only_reference_path(
                self.packet, snapshot, valid, self.cache))
        self.cache.assert_not_called()

    def test_javascript_reference_hints_mask_trivia_and_preserve_line_numbers(self):
        self.javascript_source(
            'throw new Error("must never execute cached source");\n'
            '// target\n/* target */\nconst message = "target";\n'
            "const template = `target ${owner.target}`;\n"
            + "\n" * 200
            + "function producer() { return target(); }\n"
            + "\n" * 200
            + "function consumer() { return other.target(); }\n"
        )
        self.assertEqual([r["start"] for r in self.requests()], [198, 399])
        self.cache.assert_called_once_with(REPO, COMMIT, self.path)

    def test_javascript_unsupported_syntax_and_identifier_suffixes_abstain(self):
        for raw in (
            "const regex = /target/; target();",
            "const ratio = value / count; target();",
            "const message = `x ${other.call()}`; target();",
            "const message = `x ${`target`}`; target();",
            'const message = "unterminated; target();',
            "/* unterminated target",
            "const value = target$other; const $target = 1;",
        ):
            self.javascript_source(raw)
            self.assertEqual(self.requests(), [])
        # References in an admitted simple template are still intentionally opaque.
        self.javascript_source("const template = `${target}`;")
        self.assertEqual(self.requests(), [])

    def test_javascript_emitted_followup_supplies_hidden_producer_contract(self):
        self.javascript_source(
            "type target = { statusCode?: number };\n"
            + "\n" * 120
            + "async function producer(): Promise<target> {\n"
            + "  try { return await transport(); }\n"
            + "  catch (error) { return { statusCode: error.statusCode }; }\n}\n"
            + "\n" * 200
            + "async function consumer(): Promise<target[]> {\n"
            + "  return Promise.allSettled([producer()]);\n}\n"
        )
        self.check_emitted_followup(
            self.path, ("statusCode: error.statusCode", "Promise.allSettled")
        )

    def test_typescript_type_declaration_does_not_displace_unseen_producer(self):
        self.javascript_source(
            "export type target = { statusCode?: number };\n"
            + "\n" * 170
            + "async function producer(): Promise<target> {\n"
            + "  try { return await transport(); }\n"
            + "  catch (error) { return { statusCode: error.statusCode }; }\n}\n"
            + "\n" * 35
            + "async function consumer(): Promise<target[]> {\n"
            + "  return Promise.allSettled([producer()]);\n}\n"
        )
        self.packet["sources"][0].update(start_line=215, end_line=300)
        result = self.requests()
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["start"], 164)
        selected = self.raw.splitlines()[
            result[0]["start"] - 1 : result[0]["start"] + 79
        ]
        self.assertIn(
            "  catch (error) { return { statusCode: error.statusCode }; }", selected
        )

    def test_python_refs_ignore_docs_definitions_imports_and_stores_without_execution(
        self,
    ):
        self.python_source(
            'raise RuntimeError("must never execute cached source")\n'
            '# target\n"""target()"""\nfrom external import target\n'
            'target = None\ndef target():\n    """target"""\n    pass\n'
            + "\n" * 200
            + "def producer():\n    return target()\n"
            + "\n" * 200
            + "def consumer():\n    return other.target()\n"
        )
        result = self.requests()
        # Both short functions fit the existing80-line window; keep their entry
        # context instead of starting eight lines before the occurrence.
        self.assertEqual([r["start"] for r in result], [209, 411])
        self.cache.assert_called_once_with(REPO, COMMIT, self.path)
        self.packet["sources"][0].update(end_line=1000)
        self.assertEqual(self.requests(), [])

    def test_python_invalid_missing_dynamic_and_unsupported_syntax_abstain(self):
        for raw in (
            "def broken(:",
            'getattr(obj, "target")()\n',
            'text = f"target()"\n',
            "target = 1\n",
            None,
        ):
            self.python_source(raw)
            self.assertEqual(self.requests(), [])

    def test_python_shadowed_and_conditional_refs_are_not_reachability_proof(self):
        self.python_source(
            "def f(target):\n    if False:\n        return target()\n"
            + "\n" * 200
            + 'def g():\n    return f"{other.target()}"\n'
        )
        self.packet["sources"][0].update(start_line=1, end_line=1)
        self.assertEqual(len(self.requests()), 2)

    def test_python_guarded_import_supplies_condition_and_binding_syntax(self):
        for block in (
            "if AVAILABLE:\n    from optional_backend import target\n",
            "try:\n    from optional_backend import target\nexcept ImportError:\n    pass\n",
        ):
            with self.subTest(block=block):
                self.python_source(
                    'raise RuntimeError("never execute cached source")\n'
                    + "\n" * 100
                    + block
                )
                result = self.requests()
                self.assertEqual(len(result), 1)
                selected = self.raw.splitlines()[
                    result[0]["start"] - 1 : result[0]["start"] + 79
                ]
                self.assertIn(block.splitlines()[0], selected)
                self.assertIn("    from optional_backend import target", selected)

    def test_python_conditional_duplicate_or_local_imports_abstain(self):
        for block in (
            "if AVAILABLE:\n    from a import target\nelse:\n    from b import target\n",
            "def local():\n    from a import target\n",
            "class Local:\n    from a import target\n",
        ):
            with self.subTest(block=block):
                self.python_source("\n" * 100 + block)
                self.assertEqual(self.requests(), [])

    def test_python_distant_guard_must_be_supplied_or_fit_the_window(self):
        self.python_source(
            "\n" * 100
            + "if AVAILABLE:\n"
            + "\n" * 100
            + "    from optional_backend import target\n"
        )
        self.assertEqual(self.requests(), [])
        self.packet["sources"][0].update(start_line=101, end_line=101)
        result = self.requests()
        self.assertEqual(len(result), 1)
        self.assertLessEqual(result[0]["start"], 202)
        self.assertGreater(result[0]["start"] + 80, 202)

    def test_python_emitted_followup_supplies_consumer_not_repeat_definition(self):
        self.python_source(
            "def target(value):\n    return value\n"
            + "\n" * 200
            + "def producer():\n    return target(value)\n"
            + "\n" * 200
            + "def consumer():\n    return other.target(value)\n"
        )
        self.check_emitted_followup(self.path, ("target(value)", "other.target(value)"))

    def test_python_small_caller_keeps_entry_transform_inside_same_read(self):
        for declaration in ("def caller(values):", "async def caller(values):"):
            with self.subTest(declaration=declaration):
                self.python_source(
                    'raise AssertionError("must never execute source")\n'
                    + "\n" * 100 + declaration + "\n"
                    + "    normalized = normalize(values)\n"
                    + "    pass\n" * 20
                    + "    return target(normalized)\n"
                )
                result = self.requests()
                self.assertEqual(len(result), 1)
                self.assertEqual(result[0]["max_lines"], 80)
                selected = "\n".join(self.raw.splitlines()[result[0]["start"] - 1:result[0]["start"] + 79])
                self.assertIn(declaration, selected)
                self.assertIn("normalized = normalize(values)", selected)
                self.assertIn("return target(normalized)", selected)
        self.check_emitted_followup(
            self.path, ("normalized = normalize(values)", "return target(normalized)"),
            expected_reads=1,
        )

    def test_python_seen_call_still_exposes_unseen_small_caller_entry_once(self):
        self.python_source(
            "\n" * 100 + "def caller(values):\n"
            + "    normalized = normalize(values)\n"
            + "    pass\n" * 20
            + "    return target(normalized)\n"
        )
        lines = self.raw.splitlines()
        call = next(n for n, text in enumerate(lines, 1) if "return target" in text)
        self.packet["sources"][0].update(start_line=call-8, end_line=call, text=lines[call-1])
        result = self.requests()
        self.assertEqual(len(result), 1)
        selected = "\n".join(lines[result[0]["start"] - 1:result[0]["start"] + 79])
        self.assertIn("normalized = normalize(values)", selected)
        self.assertIn("return target(normalized)", selected)
        self.packet["sources"].append({
            "url": self.packet["sources"][0]["url"], "text": selected,
            "start_line": result[0]["start"], "end_line": min(len(lines), result[0]["start"] + 79),
        })
        self.assertEqual(self.requests(), [])

    def test_python_large_caller_keeps_existing_bounded_occurrence_window(self):
        self.python_source(
            "\n" * 100 + "def caller(values):\n"
            + "    normalized = normalize(values)\n"
            + "    pass\n" * 100 + "    return target(normalized)\n"
        )
        call = next(n for n, text in enumerate(self.raw.splitlines(), 1) if "return target" in text)
        self.assertEqual(self.requests(), [{"path": self.path, "start": call-8, "max_lines": 80}])

    def test_python_short_but_large_text_caller_does_not_hide_requested_use(self):
        self.python_source(
            "\n" * 100 + "def caller(values):\n"
            + "    description = '" + "x" * 10000 + "'\n"
            + "    pass\n" * 20 + "    return target(values)\n"
        )
        call = next(n for n, text in enumerate(self.raw.splitlines(), 1) if "return target" in text)
        self.assertEqual(self.requests(), [{"path": self.path, "start": call-8, "max_lines": 80}])
        self.check_emitted_followup(self.path, ("return target(values)", "return target(values)"), expected_reads=1)

    def test_python_constant_request_reaches_hidden_literal_assignment(self):
        self.python_source(
            'raise RuntimeError("must never execute cached source")\n'
            + "\n" * 26
            + "CONTINUATION_BACKLOG = 64\n"
            + "\n" * 67
            + "def check(items):\n"
            + "    return len(items) > CONTINUATION_BACKLOG\n"
        )
        self.packet["sources"][0].update(
            start_line=74,
            end_line=175,
            text="97:     return len(items) > CONTINUATION_BACKLOG",
        )
        result = self.requests("references(CONTINUATION_BACKLOG)")
        self.assertEqual(result, [{"path": self.path, "start": 20, "max_lines": 80}])
        self.check_emitted_followup(
            self.path,
            ("CONTINUATION_BACKLOG = 64", "return len(items)"),
            request="references(CONTINUATION_BACKLOG)",
            expected_reads=1,
        )

    def test_python_annotated_literal_and_existing_read_budget(self):
        self.python_source(
            "FIRST_LIMIT: int = 64\n" + "\n" * 200 + "LAST_LIMIT = 128\n"
        )
        self.packet["sources"][0].update(start_line=100, end_line=150)
        self.assertEqual(
            len(self.requests("references(FIRST_LIMIT) references(LAST_LIMIT)")), 2
        )
        self.assertEqual(
            len(
                self.requests("references(FIRST_LIMIT) references(LAST_LIMIT)", limit=1)
            ),
            1,
        )
        self.packet["sources"][0].update(start_line=1, end_line=1000)
        self.assertEqual(self.requests("references(FIRST_LIMIT)"), [])

    def test_python_constant_hints_abstain_on_ambiguous_or_nonliteral_bindings(self):
        for raw in (
            "LIMIT = 1\nLIMIT = 2\n",
            "LIMIT = 1\nif flag:\n    LIMIT = 2\n",
            "LIMIT = 1\ndef f(LIMIT):\n    pass\n",
            "LIMIT = 1\nfrom other import LIMIT\n",
            "LIMIT = 1\nimport other as LIMIT\n",
            "LIMIT = 1\ndef LIMIT():\n    pass\n",
            "LIMIT = 1\nclass LIMIT:\n    pass\n",
            "LIMIT = 1\nfrom other import *\n",
            "LIMIT = 1\ntry:\n    pass\nexcept Exception as LIMIT:\n    pass\n",
            "LIMIT = 1\nmatch value:\n    case LIMIT:\n        pass\n",
            "LIMIT = 1\ndel LIMIT\n",
            "LIMIT = get_value()\n",
            "def f():\n    LIMIT = 64\n",
            "class Config:\n    LIMIT = 64\n",
            "LIMIT = OTHER = 64\n",
            "LIMIT: int\n",
        ):
            with self.subTest(raw=raw):
                self.python_source(raw)
                self.packet["sources"][0].update(start_line=100, end_line=150)
                self.assertEqual(
                    _python_literal_assignments(ast.parse(raw), ["LIMIT"]), set()
                )
                if "import" not in raw and "class LIMIT" not in raw:
                    self.assertEqual(self.requests("references(LIMIT)"), [])
                # Existing import/class-declaration fallbacks remain hints;
                # it must not make the ambiguous assignment a constant match.

    def test_python_assignment_hint_does_not_resolve_receiver_or_lowercase_name(self):
        self.python_source("LIMIT = 64\nlowercase = 64\n")
        self.packet["sources"][0].update(start_line=100, end_line=150)
        self.assertEqual(self.requests("references(config.LIMIT)"), [])
        self.assertEqual(self.requests("references(lowercase)"), [])

    def test_emitted_followup_replaces_reads_and_keeps_exact_pin_and_bounds(self):
        self.check_emitted_followup(PATH, ("write(target)", "read(target)"))

    def test_emitted_current_references_keep_historical_primary_separate(self):
        self.packet["sources"][0]["url"] = URL.replace(COMMIT, "b" * 40)
        self.packet["sources"][0].update(start_line=1, end_line=1000)
        self.check_emitted_followup(
            PATH, ("write(target)", "read(target)"),
            request=f"references(target) in {PATH}",
        )

    def test_requested_conditional_assignment_precedes_other_references(self):
        self.raw = (
            'raise RuntimeError("fixture source must never execute")\n'
            'if sys.version_info >= (3, 15):\n'
            '    Alias = native_alias\n'
            'else:\n'
            '    if sys.version_info < (3, 10):\n'
            '        _EXCLUSIONS = frozenset({"__copy__", "__reduce__"})\n'
            '        class Alias:\n'
            '            def __getattr__(self, name):\n'
            '                if name in _EXCLUSIONS:\n'
            '                    raise AttributeError(name)\n'
            + '\n' * 200
            + 'def consumer():\n    return Alias()\n'
        )
        path = "src/types.py"
        self.packet["sources"] = [{
            "url": f"https://raw.githubusercontent.com/{REPO}/{COMMIT}/{path}",
            "start_line": 7, "end_line": 10,
            "text": "\n".join(f"{i}: {line}" for i, line in enumerate(
                self.raw.splitlines(), 1) if 7 <= i <= 10),
        }]
        self.check_emitted_followup(
            path, ('_EXCLUSIONS = frozenset(', 'if sys.version_info < (3, 10):'),
            request='请求definition(_EXCLUSIONS) 与 references(Alias)',
            expected_reads=1,
        )

    def check_emitted_followup(
        self, path, expected, *, request="Inspect references(target)", expected_reads=2,
    ):
        raw = self.raw
        url = self.packet["sources"][0]["url"]
        body = raw.encode("utf-8")
        blob = hashlib.sha1(b"blob " + str(len(body)).encode() + b"\0" + body).hexdigest()

        class Reader(context.PublicContext):
            def snapshot(self, repo, ref="main"):
                return {"commit": COMMIT, "files": [path], "blobs": {path: blob}}

            def cached_source_text(self, repo, commit, path):
                return raw

            def _read(self, *args, **kwargs):
                return raw

            def duplicate_sources(self, *args):
                return []

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scout.initialize(root)
            config = root / "config.json"
            config.write_text(
                json.dumps(
                    {
                        "objective": "Offline context test",
                        "queue_target": 4,
                        "repos": [
                            {
                                "repo": REPO,
                                "source_prefixes": ["src/"],
                                "question": "Check consumers",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            reader = Reader(root)
            with patch.object(
                research, "lesson_suggestions", return_value={"status": "NO_MATCH"}
            ):
                producer = research.ResearchProducer(root, config, context=reader)
                producer.lessons = []
                spec = producer.config["repos"][0]
                producer.emit("old", spec, self.packet["sources"], "source_audit")
                with scout.connect(root) as db:
                    db.execute(
                        "UPDATE jobs SET state='NEEDS_CONTEXT',finished=?,result=?",
                        (
                            time.time(),
                            scout.dumps(
                                {
                                    "analysis": {
                                        "title": "kernel.cu consumer",
                                        "hypothesis": "Unverified alias",
                                        "decision": "needs_context",
                                        "next_check": request,
                                        "evidence": [],
                                    }
                                }
                            ),
                        ),
                    )
                with patch.object(reader, "source", wraps=reader.source) as reads:
                    self.assertTrue(producer.followup(spec, {}))
                self.assertEqual(reads.call_count, expected_reads)
                with scout.connect(root) as db:
                    rows = [
                        json.loads(row[0])
                        for row in db.execute("SELECT packet FROM jobs")
                    ]
                emitted = next(row for row in rows if "untrusted_prior_analysis" in row)
                evidence = emitted["sources"]
                self.assertTrue(any(expected[0] in s["text"] for s in evidence))
                self.assertTrue(any(expected[1] in s["text"] for s in evidence))
                self.assertEqual(evidence[0]["url"], url)
                current_url = f"https://raw.githubusercontent.com/{REPO}/{COMMIT}/{path}"
                self.assertTrue(all(s["url"] == current_url for s in evidence[1:]))
                self.assertTrue(
                    all(len(s["text"].splitlines()) <= 80 for s in evidence[1:])
                )
                self.assertFalse(
                    any("requested_definition_complete" in s for s in evidence)
                )


class RequestedAssignmentTests(unittest.TestCase):
    path = "src/types.py"
    url = f"https://raw.githubusercontent.com/{REPO}/{COMMIT}/{path}"

    def setUp(self):
        self.raw = (
            'raise RuntimeError("never import or evaluate this fixture")\n'
            'if sys.version_info >= (3, 15):\n'
            '    Alias = native_alias\n'
            'else:\n'
            '    if sys.version_info < (3, 10):\n'
            '        _LIMITS = frozenset({"__copy__", "__reduce__"})\n'
            '        use(_LIMITS)\n'
        )
        self.request = "definition(_LIMITS)"

    def select(self, *, raw=None, blob=None, sources=None, request=None):
        raw = self.raw if raw is None else raw
        body = raw.encode()
        snapshot = {"commit": COMMIT, "files": [self.path], "blobs": {
            self.path: blob or hashlib.sha1(b"blob " + str(len(body)).encode() + b"\0" + body).hexdigest(),
        }}
        packet = {"repo": REPO, "sources": sources or [{
            "url": self.url, "text": f"7: {raw.splitlines()[-1]}",
            "start_line": 7, "end_line": 7,
        }]}
        return symbol_references.cached_assignment_requests(
            packet, snapshot, {"next_check": request or self.request}, lambda *args: raw,
        )

    def test_guards_and_unevaluated_initializer_are_visible_source_only(self):
        [request] = self.select()
        self.assertEqual(request["start"], 2)
        self.assertEqual(request["max_lines"], 5)
        self.assertEqual(request["reference_scan"]["guard_lines"], [2, 5])
        self.assertEqual(request["reference_scan"]["assignment_line"], 6)
        self.assertFalse(request["reference_scan"]["complete"])
        self.assertNotIn("requested_definition_complete", request)
        # A call-shaped initializer is text, not a safely evaluated constant.
        self.assertTrue(self.select(raw=self.raw.replace('frozenset({"__copy__", "__reduce__"})', 'never_call_this()')))

    def test_annotated_assignment_is_supported_but_valueless_annotation_is_not(self):
        self.assertTrue(self.select(raw=self.raw.replace('_LIMITS =', '_LIMITS: object =')))
        self.assertEqual(self.select(raw=self.raw.replace('_LIMITS = frozenset({"__copy__", "__reduce__"})', '_LIMITS: object')), [])

    def test_other_bindings_or_nonmodule_scopes_stay_ambiguous(self):
        for extra in (
            "\n_LIMITS = other\n", "\nimport alternate as _LIMITS\n",
            "\ndef f(_LIMITS): pass\n", "\ndef f():\n    _LIMITS = other\n",
            "\nclass _LIMITS: pass\n", "\nfrom alternate import *\n",
            "\nif ready:\n    del _LIMITS\n", "\nif (_LIMITS := other): pass\n",
        ):
            with self.subTest(extra=extra):
                self.assertEqual(self.select(raw=self.raw + extra), [])
        for raw in ("class C:\n    _LIMITS = 1\nuse(_LIMITS)\n",
                    "def f():\n    _LIMITS = 1\nuse(_LIMITS)\n"):
            with self.subTest(raw=raw):
                self.assertEqual(self.select(raw=raw), [])

    def test_ordinary_requests_and_explicit_line_choices_are_not_rewritten(self):
        for request in ("references(_LIMITS)", "definition(C._LIMITS)",
                        "definition(_limits)", "definition(_LIMITS) lines 2-4",
                        "definition(_LIMITS) definition(Other)", "mydefinition(_LIMITS)"):
            with self.subTest(request=request):
                self.assertEqual(self.select(request=request), [])

    def test_changed_cache_or_excessive_guard_context_does_not_add_a_read(self):
        self.assertEqual(self.select(blob="0" * 40), [])
        self.assertEqual(self.select(raw=self.raw.replace('else:\n', 'else:\n' + '\n' * 100)), [])

    def test_unavailable_cache_keeps_existing_fallback(self):
        packet = {"repo": REPO, "sources": [{"url": self.url, "text": "7: use(_LIMITS)"}]}
        snapshot = {"commit": COMMIT, "files": [self.path], "blobs": {self.path: "a" * 40}}
        self.assertEqual(symbol_references.cached_assignment_requests(
            packet, snapshot, {"next_check": self.request}, Mock(side_effect=OSError)), [])

    def test_only_exact_supplied_lines_suppress_a_repeat(self):
        source = {"url": self.url, "text": "\n".join(
            f"{i}: {line}" for i, line in enumerate(self.raw.splitlines(), 1))}
        self.assertEqual(self.select(sources=[source]), [])
        changed = dict(source, text=source["text"].replace('"__copy__"', '"wrong"'))
        self.assertTrue(self.select(sources=[changed]))

    def test_ambiguous_visible_files_require_an_explicit_observed_path(self):
        sources = [{"url": self.url, "text": "7: use(_LIMITS)"}, {
            "url": f"https://raw.githubusercontent.com/{REPO}/{COMMIT}/tests/types.py",
            "text": "1: use(_LIMITS)",
        }]
        self.assertEqual(self.select(sources=sources), [])
        self.assertTrue(self.select(sources=sources, request="src/types.py definition(_LIMITS)"))


if __name__ == "__main__":
    unittest.main()
