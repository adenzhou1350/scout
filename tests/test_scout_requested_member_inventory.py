"""Missing requested methods expose bounded syntax, never an inferred body."""
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from kimi_scout_context import PublicContext
from scout_requested_definition import requested_member_inventory

RAW = "class Executor(Base):\n    def __init__(self):\n        pass\n" + "\n" * 140 + (
    "    async def forward(self, value):\n        return value\n")


class RequestedMemberInventoryTests(unittest.TestCase):
    def test_missing_owner_is_explicit_even_when_method_name_occurs_in_comment(self):
        raw = '# load_weights is delegated by the model\ndef FusedMoEFactory():\n    pass\n'
        with tempfile.TemporaryDirectory() as folder:
            ctx = PublicContext(Path(folder))
            url = 'https://raw.githubusercontent.com/o/r/' + 'a' * 40 + '/mod.py'
            with patch.object(ctx, 'source_body', return_value=(url, raw)) as read:
                source = ctx.source('o/r', 'a' * 40, 'mod.py', max_lines=2,
                                    request_hints='definition(FusedMoE.load_weights)')
            read.assert_called_once()
            self.assertIn('requested_owner_declaration', source)
            observation = source['requested_owner_declaration']
            self.assertEqual(observation['requested'], 'FusedMoE.load_weights')
            self.assertEqual(observation['local_class_declarations'], 0)
            self.assertEqual(observation['source_url'], url)
            self.assertEqual(observation['source_sha256'], hashlib.sha256(raw.encode()).hexdigest())
            self.assertIn('aliases', observation['scope'])
            self.assertNotIn('requested_identifier_absence', source)
            self.assertNotIn('requested_definition', source)
            self.assertLessEqual(len(source['text'].splitlines()), 2)

    def test_missing_owner_does_not_resolve_imported_alias(self):
        raw = 'from external import Worker as FusedMoE\n# load_weights\n'
        with tempfile.TemporaryDirectory() as folder:
            ctx = PublicContext(Path(folder))
            url = 'https://raw.githubusercontent.com/o/r/' + 'a' * 40 + '/mod.py'
            with patch.object(ctx, 'source_body', return_value=(url, raw)):
                source = ctx.source('o/r', 'a' * 40, 'mod.py',
                                    request_hints='definition(FusedMoE.load_weights)')
            self.assertIn('requested_owner_declaration', source)
            observation = source['requested_owner_declaration']
            self.assertIn('runtime', observation['scope'])
            self.assertNotIn('requested_definition', source)

    def test_missing_owner_observation_abstains_on_ambiguous_or_unparsed_requests(self):
        cases = [
            ('# load_weights\nclass FusedMoE(Base): pass\n', 'definition(FusedMoE.load_weights)'),
            ('# load_weights\nclass FusedMoE(:\n', 'definition(FusedMoE.load_weights)'),
            ('# load_weights\n', 'definition(FusedMoE..load_weights)'),
            ('# load_weights\n', 'definition(FusedMoE.load_weights) or definition(Other.load_weights)'),
            ('# load_weights\n', 'references(FusedMoE.load_weights)'),
        ]
        with tempfile.TemporaryDirectory() as folder:
            ctx = PublicContext(Path(folder))
            url = 'https://raw.githubusercontent.com/o/r/' + 'a' * 40 + '/mod.py'
            for raw, request in cases:
                with self.subTest(request=request, raw=raw), patch.object(ctx, 'source_body', return_value=(url, raw)):
                    source = ctx.source('o/r', 'a' * 40, 'mod.py', request_hints=request)
                self.assertNotIn('requested_owner_declaration', source)

    def test_missing_call_exposes_forward_location_without_selecting_it(self):
        result = requested_member_inventory(RAW.splitlines(), "definition(Executor.__call__)")
        self.assertEqual(result["requested"], "Executor.__call__")
        self.assertEqual(result["methods"], [
            {"name": "__init__", "declaration_line": 2, "end_line": 3},
            {"name": "forward", "declaration_line": 144, "end_line": 145}])
        self.assertIn("inheritance", result["scope"])
        self.assertNotIn("requested_definition", result)

    def test_invalid_ambiguous_or_incidental_requests_abstain(self):
        for request in ("Executor.__call__", "definition(Executor)",
                        "definition(Executor.__call__", "xdefinition(Executor.__call__)",
                        "definition(Executor.__call__) definition(Other.run)",
                        "references(Executor) definition(Executor.__call__)",
                        "definition(Executor.__call__) definition(Executor.__call__)",
                        "definition(Executor.inner.__call__)"):
            with self.subTest(request=request):
                self.assertIsNone(requested_member_inventory(RAW.splitlines(), request))
        self.assertIsNone(requested_member_inventory(
            (RAW + "\nclass Executor: pass\n").splitlines(), "definition(Executor.__call__)"))

    def test_existing_and_assignment_based_members_abstain(self):
        for addition in ("    def __call__(self): pass\n", "    __call__ = external\n",
                         "    if flag:\n        __call__ = external\n",
                         "    if flag:\n        def __call__(self): pass\n",
                         "    class __call__: pass\n"):
            with self.subTest(addition=addition):
                self.assertIsNone(requested_member_inventory(
                    (RAW + addition).splitlines(), "definition(Executor.__call__)"))

    def test_catalog_cap_excludes_nested_and_conditional_methods(self):
        raw = "class Executor:\n" + "".join(
            f"    def method{i}(self): pass\n" for i in range(20)) + (
                "    class Nested:\n        def hidden(self): pass\n"
                "    if flag:\n        def conditional(self): pass\n")
        result = requested_member_inventory(raw.splitlines(), "definition(Executor.missing)")
        self.assertEqual(result["total_direct_methods"], 20)
        self.assertEqual(len(result["methods"]), 16)
        self.assertTrue(result["truncated"])
        self.assertEqual(result["methods"][-1]["name"], "method15")
        self.assertLess(len(json.dumps(result)), 2400)

    def test_context_keeps_same_read_window_and_no_complete_body_claim(self):
        with tempfile.TemporaryDirectory() as folder:
            ctx = PublicContext(Path(folder))
            url = "https://raw.githubusercontent.com/o/r/" + "a" * 40 + "/mod.py"
            with patch.object(ctx, "source_body", return_value=(url, RAW)) as read:
                result = ctx.source("o/r", "a" * 40, "mod.py", start=None,
                                    max_lines=3, request_hints="definition(Executor.__call__)")
            read.assert_called_once()
            self.assertNotIn("requested_definition", result)
            self.assertNotIn("requested_definition_complete", result)
            self.assertLessEqual(result["end_line"] - result["start_line"] + 1, 3)
            self.assertIn("requested_member_inventory", result)
            for selection in ({"start": 1}, {"exact_hint": "class Executor"}):
                with patch.object(ctx, "source_body", return_value=(url, RAW)):
                    explicit = ctx.source("o/r", "a" * 40, "mod.py", max_lines=3,
                                          request_hints="definition(Executor.__call__)", **selection)
                self.assertNotIn("requested_member_inventory", explicit)

    def test_missing_member_window_starts_at_its_owner_not_an_incidental_hint(self):
        raw = "def dispatcher(value):\n    return value\n" + "\n" * 200 + RAW
        with tempfile.TemporaryDirectory() as folder:
            ctx = PublicContext(Path(folder))
            url = "https://raw.githubusercontent.com/o/r/" + "a" * 40 + "/mod.py"
            with patch.object(ctx, "source_body", return_value=(url, raw)) as read:
                result = ctx.source(
                    "o/r", "a" * 40, "mod.py", hints="def dispatcher(",
                    max_lines=12, request_hints="definition(Executor.__call__)",
                )
            read.assert_called_once()
            self.assertEqual(result["start_line"], result["requested_member_inventory"]["class_line"])
            self.assertTrue(result["text"].splitlines()[0].endswith("class Executor(Base):"))
            self.assertNotIn("requested_definition", result)
            self.assertNotIn("requested_definition_complete", result)
            self.assertLessEqual(len(result["text"].splitlines()), 12)


if __name__ == "__main__":
    unittest.main()
