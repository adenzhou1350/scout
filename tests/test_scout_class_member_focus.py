"""Explicit member focus must not spend both reads on a class prefix."""

import hashlib
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import kimi_scout as scout
from kimi_scout_context import PublicContext
from kimi_scout_research import ResearchProducer
from scout_import_context import import_requests
from scout_requested_definition import (
    cached_definition_pair_requests,
    cached_long_definition_requests,
)


def blob(raw):
    data = raw.encode('utf8')
    return hashlib.sha1(b'blob '+str(len(data)).encode()+b'\0'+data).hexdigest()


class ClassMemberFocusTests(unittest.TestCase):
    def setUp(self):
        self.repo, self.pin = 'owner/project', 'a'*40
        self.primary, self.target = 'src/caller.py', 'src/base.py'
        self.raw = {
            self.primary: 'raise AssertionError("do not execute")\nfrom .base import Base as ChosenBase\n',
            self.target: ('raise AssertionError("do not execute")\nclass Base:\n'
                          '    def create_weights(self):\n        return "create-complete"\n'
                          + '    # unrelated class detail\n'*140
                          + '    def apply(self, x):\n        return "apply-complete"\n'),
        }
        self.bind()

    def bind(self):
        self.snapshot = {'commit': self.pin, 'files': list(self.raw),
                         'blobs': {p: blob(raw) for p, raw in self.raw.items()}}
        self.packet = {'repo': self.repo, 'sources': [{'url': self.url(self.primary), 'text': self.raw[self.primary]}]}

    def url(self, path):
        return f'https://raw.githubusercontent.com/{self.repo}/{self.pin}/{path}'

    def cached(self, repo, pin, path):
        self.assertEqual((repo, pin), (self.repo, self.pin))
        return self.raw.get(path)

    def select(self, request='definition(ChosenBase)（重点 create_weights/apply）', **kwargs):
        return import_requests(self.packet, self.snapshot, {'next_check': request}, self.cached, **kwargs)

    def test_import_alias_focus_delivers_two_complete_methods_through_real_reader(self):
        requests = self.select()
        self.assertEqual([r['request_hints'] for r in requests],
                         ['definition(Base.create_weights)', 'definition(Base.apply)'])
        with tempfile.TemporaryDirectory() as directory:
            reader = PublicContext(Path(directory))
            with (patch.object(reader, 'snapshot', return_value=self.snapshot),
                  patch.object(reader, '_read', return_value=self.raw[self.target]) as read):
                sources = [reader.source(self.repo, self.pin, **r) for r in requests]
        self.assertEqual(read.call_count, 1)
        self.assertTrue(all(s['requested_definition_complete'] for s in sources))
        self.assertIn('create-complete', sources[0]['text'])
        self.assertIn('apply-complete', sources[1]['text'])
        self.assertNotIn('unrelated class detail', sources[0]['text']+sources[1]['text'])
        self.assertTrue(all(len(s['text'].splitlines()) <= 80 for s in sources))

    def test_observed_class_focus_preempts_whole_class_split(self):
        self.packet['sources'] = [{'url': self.url(self.target), 'text': self.raw[self.target]}]
        analysis = {'next_check': 'definition(Base) (focus: create_weights/apply)'}
        self.assertEqual(cached_long_definition_requests(self.packet, self.snapshot, analysis, self.cached), [])
        requests = cached_definition_pair_requests(self.packet, self.snapshot, analysis, self.cached)
        self.assertEqual([r['request_hints'] for r in requests],
                         ['definition(Base.create_weights)', 'definition(Base.apply)'])

    def test_other_or_ambiguous_requests_do_not_invent_member_pairs(self):
        for request in (
            'definition(ChosenBase)', 'definition(ChosenBase) discuss create_weights/apply',
            'definition(ChosenBase) (focus: create_weights/create_weights)',
            'definition(ChosenBase) (focus: create_weights/apply/other)',
            'definition(ChosenBase) (focus: create_weights/missing)',
            'definition(ChosenBase) (focus: create_weights/apply）',
            'definition(ChosenBase) (focus: create_weights/apply) references(other)',
            'definition(ChosenBase) (focus: create_weights/apply) definition(other',
            'definition(ChosenBase) (focus: create_weights/apply) lines 1-40',
        ):
            with self.subTest(request=request):
                values = self.select(request)
                self.assertFalse(any(r.get('request_hints') == 'definition(Base.apply)' for r in values))
        self.assertLessEqual(len(self.select(limit=1)), 1)

    def test_missing_or_changed_caches_cannot_authorize_focused_reads(self):
        for path, value in ((self.primary, self.raw[self.primary]+'# changed\n'),
                            (self.target, self.raw[self.target]+'# changed\n')):
            old = self.raw[path]
            self.raw[path] = value
            with self.subTest(path=path, value=value is None):
                values = self.select()
                self.assertFalse(any(r.get('request_hints') == 'definition(Base.apply)' for r in values))
            self.raw[path] = old

    def test_cold_import_target_is_verified_by_reader_not_claimed_from_cache(self):
        cached = lambda repo, pin, path: self.raw[path] if path == self.primary else None
        requests = import_requests(self.packet, self.snapshot,
                                   {'next_check': 'definition(ChosenBase) (focus on create_weights/apply)'}, cached)
        self.assertEqual(len(requests), 2)
        with tempfile.TemporaryDirectory() as directory:
            reader = PublicContext(Path(directory))
            with (patch.object(reader, 'snapshot', return_value=self.snapshot),
                  patch.object(reader, '_read', return_value=self.raw[self.target]) as read):
                sources = [reader.source(self.repo, self.pin, **r) for r in requests]
        self.assertEqual(read.call_count, 1)
        self.assertEqual([s['requested_definition']['name'] for s in sources], ['create_weights', 'apply'])
        self.assertTrue(all(s['requested_definition_complete'] for s in sources))

    def test_long_members_and_unrelated_paths_keep_bounded_fallback(self):
        self.raw[self.target] = ('class Base:\n    def create_weights(self):\n'
                                 + '        pass\n'*81
                                 + '    def apply(self, x):\n        return x\n')
        self.bind()
        self.assertFalse(any(r.get('request_hints') == 'definition(Base.apply)' for r in self.select()))
        self.assertEqual(self.select('definition(ChosenBase) (focus: create_weights/apply) in wrong.py'), [])

    def test_ambiguous_imports_do_not_select_a_method_owner(self):
        self.raw['src/other.py'] = self.raw[self.target]
        self.raw[self.primary] += 'from .other import Base as ChosenBase\n'
        self.bind()
        self.assertEqual(self.select(), [])

    def test_rebound_or_locally_shadowed_import_does_not_supply_focused_members(self):
        original = self.raw[self.primary]
        for extra in ('ChosenBase = other\n', 'class ChosenBase: pass\n',
                      'def f(ChosenBase): pass\n', 'del ChosenBase\n'):
            self.raw[self.primary] = original + extra
            self.bind()
            with self.subTest(extra=extra):
                self.assertFalse(any(r.get('request_hints') == 'definition(Base.apply)' for r in self.select()))

    def test_cold_missing_method_is_not_reported_as_a_complete_class_or_method(self):
        self.raw[self.target] = 'class Base:\n    def create_weights(self):\n        return 1\n'
        self.bind()
        cached = lambda repo, pin, path: self.raw[path] if path == self.primary else None
        requests = import_requests(self.packet, self.snapshot,
                                   {'next_check': 'definition(ChosenBase) (focus: create_weights/apply)'}, cached)
        self.assertEqual(len(requests), 2)
        with tempfile.TemporaryDirectory() as directory:
            reader = PublicContext(Path(directory))
            with (patch.object(reader, 'snapshot', return_value=self.snapshot),
                  patch.object(reader, '_read', return_value=self.raw[self.target])):
                sources = [reader.source(self.repo, self.pin, **r) for r in requests]
        self.assertTrue(sources[0]['requested_definition_complete'])
        self.assertIsNot(sources[1].get('requested_definition_complete'), True)
        self.assertNotIn('requested_definition', sources[1])

    def test_actual_followup_emits_both_complete_methods_with_two_reads(self):
        owner = self

        class Reader(PublicContext):
            def __init__(self, root):
                super().__init__(root)
                self.acquired = set()

            def snapshot(self, *args, **kwargs):
                return owner.snapshot

            def cached_source_text(self, repo, pin, path):
                return owner.raw[path] if path == owner.primary or path in self.acquired else None

            def _source_text(self, repo, blob, url):
                path = url.removeprefix(f'https://raw.githubusercontent.com/{owner.repo}/{owner.pin}/')
                self.acquired.add(path)
                return owner.raw[path], 'offline-fixture'

            def _read(self, *args, **kwargs):
                raise AssertionError('No fetch or source execution')

            def duplicate_sources(self, *args, **kwargs):
                return []

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scout.initialize(root)
            config = root/'config.json'
            config.write_text(json.dumps({'objective': 'Read requested members', 'queue_target': 4,
                'repos': [{'repo': self.repo, 'source_prefixes': ['src/'], 'question': 'Check caller',
                           'followup_import_context': True}]}))
            reader = Reader(root)
            with (patch('kimi_scout_research.lesson_suggestions', return_value={'status': 'NO_MATCH'}),
                  patch('kimi_scout_research.discussion_sources', return_value=[])):
                producer = ResearchProducer(root, config, context=reader)
                producer.lessons = []
                spec = producer.config['repos'][0]
                self.assertTrue(producer.emit('parent', spec, self.packet['sources'], 'source_audit'))
                with scout.connect(root) as db:
                    analysis = {'next_check': 'definition(ChosenBase)（重点 create_weights/apply）',
                                'decision': 'needs_context', 'title': 'Inspect exact caller methods'}
                    db.execute("UPDATE jobs SET state='NEEDS_CONTEXT',finished=?,result=?",
                               (time.time(), json.dumps({'analysis': analysis})))
                with patch.object(reader, 'source', wraps=reader.source) as reads:
                    self.assertTrue(producer.followup(spec, {}))
                self.assertEqual(reads.call_count, 2)
            with scout.connect(root) as db:
                packets = [json.loads(row[0]) for row in db.execute('SELECT packet FROM jobs')]
            child = next(p for p in packets if p.get('research', {}).get('parent_job_id'))
            methods = [s for s in child['sources'] if s.get('requested_definition_complete') is True]
            self.assertEqual([s['requested_definition']['name'] for s in methods], ['create_weights', 'apply'])
            self.assertLessEqual(len(scout.build_prompt(scout.dumps(child)).encode()), scout.MAX_INPUT_BYTES)


if __name__ == '__main__':
    unittest.main()
