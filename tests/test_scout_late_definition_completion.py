"""A newly readable body can replace a spare slot, never add a third one."""
import copy
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from scout_requested_definition import (
    complete_definition_windows,
    newly_cached_definition_tail,
)
from tests.test_scout_explicit_definition_route import REVISION, TARGET, CachedContext


class LateDefinitionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.analysis = {'next_check': 'definition(build_dispatch) in src/factory.py'}
        self.packet = {'repo': 'a/b', 'sources': []}

    def fixture(self, lines=228, width=0):
        path = self.root / str(len(list(self.root.iterdir())))
        path.mkdir()
        raw = '# heading\n'*12 + 'def build_dispatch(value):\n'
        raw += ('    value += 1  # '+ 'x'*width+'\n')*(lines-2)
        raw += '    return value\n'
        context = CachedContext(path, {TARGET: raw})
        source = context.source('a/b', REVISION, TARGET, max_lines=80,
                                request_hints=self.analysis['next_check'])
        return context, source

    def tail(self, context, source, **options):
        return newly_cached_definition_tail(
            self.packet, context.tree, options.get('analysis', self.analysis),
            source, options.get('read', context.cached_source_text),
        )

    def test_exact_prefix_gets_full_bounded_remainder_without_another_read(self):
        context, source = self.fixture()
        tail = self.tail(context, source)
        self.assertEqual(tail['path'], TARGET)
        self.assertEqual(tail['start'], source['end_line']+1)
        self.assertEqual(tail['max_lines'], 148)
        self.assertEqual(tail['definition_fragment'], source['requested_definition'])
        self.assertEqual(len(context.calls), 1)

    def test_unavailable_or_changed_cached_source_abstains(self):
        context, source = self.fixture()
        for read in (None, lambda *args: None, lambda *args: context.raw[TARGET]+'# drift\n'):
            with self.subTest(read=read):
                self.assertIsNone(self.tail(context, source, read=read))

    def test_prefix_bytes_metadata_and_source_identity_are_required(self):
        context, source = self.fixture()
        variants = [
            {'text': source['text']+'\n'},
            {'start_line': source['start_line']+1},
            {'total_lines': source['total_lines']+1},
            {'url': source['url'].replace('/a/b/', '/other/repo/')},
            {'url': source['url']+'?other=1'},
            {'requested_definition_complete': True},
            {'requested_definition': {**source['requested_definition'], 'end_line': 999}},
        ]
        for change in variants:
            with self.subTest(change=change):
                self.assertIsNone(self.tail(context, {**source, **change}))

    def test_short_and_too_large_declarations_keep_the_existing_route(self):
        for lines in (5, 120, 241, 310):
            with self.subTest(lines=lines):
                context, source = self.fixture(lines=lines)
                self.assertIsNone(self.tail(context, source))

    def test_remaining_line_and_character_caps_are_not_expanded(self):
        context, source = self.fixture(lines=240)
        source = context.source('a/b', REVISION, TARGET, max_lines=70,
                                request_hints=self.analysis['next_check'])
        self.assertIsNone(self.tail(context, source))  # 170 remaining lines.
        context, source = self.fixture(width=40)
        self.assertIsNone(self.tail(context, source))  # 148 lines exceed 9000 chars.

    def test_mixed_request_and_ambiguous_declaration_abstain(self):
        context, source = self.fixture()
        self.assertIsNone(self.tail(context, source, analysis={
            'next_check': self.analysis['next_check']+' references(value)',
        }))
        changed = context.raw[TARGET]+'def build_dispatch(value):\n    return value\n'
        path = self.root/'ambiguous'
        path.mkdir()
        other = CachedContext(path, {TARGET: changed})
        self.assertIsNone(self.tail(other, copy.deepcopy(source)))

    def test_fitting_priority_requires_exact_contiguous_numbered_windows(self):
        context, first = self.fixture()
        request = self.tail(context, first)
        fragment = request.pop('definition_fragment')
        second = context.source('a/b', REVISION, **request)
        second.update(requested_definition=fragment, requested_definition_complete=False)
        self.assertEqual(complete_definition_windows([second, first]), [first, second])
        for mutation in ({'start_line': second['start_line']+1},
                         {'start_line': second['start_line']-1},
                         {'text': second['text'].replace(f"{second['start_line']}: ", 'not numbered: ', 1)},
                         {'url': second['url']+'?other'},
                         {'requested_definition': {**fragment, 'name': 'unrelated'}}):
            with self.subTest(mutation=mutation):
                self.assertEqual(complete_definition_windows([first, {**second, **mutation}]), [])


if __name__ == '__main__':
    unittest.main()
