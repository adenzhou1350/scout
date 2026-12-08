"""A missing child method may accompany its literal base, never prove dispatch."""
import copy
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import kimi_scout as scout
import kimi_scout_research as research
import scout_requested_definition as definitions
from tests.test_scout_explicit_definition_route import CachedContext, REVISION, TARGET


RAW = ('class ExpertBase:\n'
       '    @classmethod\n'
       '    def is_supported_config(cls, config):\n'
       '        return config == "parent-guard"\n'
       + '# unrelated module detail\n' * 130
       + 'class ExpertModular(ExpertBase):\n'
       '    def apply(self, value):\n'
       '        return value\n')
REQUEST = 'definition(ExpertModular.is_supported_config)'


class LiteralBaseMemberTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.ctx = CachedContext(self.root, {TARGET: RAW})
        self.packet = {'repo': 'a/b', 'sources': []}
        self.source = self.ctx.source('a/b', REVISION, TARGET, request_hints=REQUEST, max_lines=80)

    def select(self, source=None, raw=None, request=REQUEST):
        helper = getattr(definitions, 'literal_base_member_request', lambda *args: None)
        if raw is None:
            return helper(self.packet, self.ctx.tree, {'next_check': request},
                          self.source if source is None else source, self.ctx.cached_source_text)
        context = CachedContext(self.root / str(len(list(self.root.iterdir()))), {TARGET: raw})
        observed = context.source('a/b', REVISION, TARGET, request_hints=request, max_lines=80)
        return helper(self.packet, context.tree, {'next_check': request}, observed, context.cached_source_text)

    def test_separate_base_source_retains_decorators_without_resolving_child(self):
        before = copy.deepcopy(self.source)
        selected = self.select()
        self.assertIsNotNone(selected)
        relation = selected.pop('literal_base_member_context')
        base = self.ctx.source('a/b', REVISION, **selected)
        self.assertIn('parent-guard', base['text'])
        self.assertIn('@classmethod', base['text'])
        self.assertTrue(base['requested_definition_complete'])
        self.assertNotIn('requested_definition', self.source)
        self.assertEqual(self.source, before)
        self.assertIn('not resolved inheritance', relation['scope'])
        self.assertEqual(relation['candidate'], 'ExpertBase.is_supported_config')

    def test_shadowed_ambiguous_dynamic_or_imported_bases_abstain(self):
        cases = [
            RAW.replace('ExpertModular(ExpertBase)', 'ExpertModular(ExpertBase, Other)'),
            RAW.replace('ExpertModular(ExpertBase)', 'ExpertModular(module.ExpertBase)'),
            RAW.replace('class ExpertModular', 'ExpertBase = external\nclass ExpertModular'),
            RAW.replace('class ExpertModular', '@wrapper\nclass ExpertModular'),
            RAW.replace('class ExpertBase:', '@wrapper\nclass ExpertBase:'),
            RAW.replace('ExpertModular(ExpertBase)', 'ExpertModular(ExpertBase, metaclass=Meta)'),
            RAW.replace('class ExpertModular', 'class ExpertBase: pass\nclass ExpertModular'),
            RAW.replace('class ExpertModular', 'from other import ExpertBase\nclass ExpertModular'),
            RAW.replace('class ExpertBase:', 'class OtherBase:'),
            RAW.replace('    def apply', '    is_supported_config = external\n    def apply'),
        ]
        for raw in cases:
            with self.subTest(raw=raw[:50]):
                self.assertIsNone(self.select(raw=raw))

    def test_identity_inventory_and_exact_visible_bytes_are_required(self):
        for change in ({'text': self.source['text'] + 'forged'}, {'total_lines': 1},
                       {'url': self.source['url'] + '?ref=other'},
                       {'requested_member_inventory': {}}, {'start_line': True}):
            with self.subTest(change=change):
                self.assertIsNone(self.select(source={**self.source, **change}))
        self.ctx.tree['blobs'][TARGET] = 'b' * 40
        self.assertIsNone(self.select())

    def test_unrelated_requests_and_oversized_base_do_not_take_a_read(self):
        for request in (REQUEST + ' definition(Other.run)', REQUEST + ' references(ExpertBase)',
                        REQUEST + ' in wrong.py'):
            self.assertIsNone(self.select(request=request))
        self.assertIsNone(self.select(raw=RAW.replace(
            '        return config == "parent-guard"', '        pass\n' * 81)))
        self.assertIsNone(self.select(raw=RAW.replace('parent-guard', 'x' * 10000)))

    def test_actual_followup_uses_two_reads_and_keeps_existing_author_evidence(self):
        primary = 'src/caller.py'
        raw = {primary: 'def caller():\n    return ExpertModular\n', TARGET: RAW}
        root = self.root / 'producer'
        scout.initialize(root)
        owner_pr = dict(url='https://github.com/a/b/pull/7',
                        text='Existing author already implementing this path.', is_pr=True)

        class Reader(CachedContext):
            def code_search_paths(self, *args, **kwargs):
                return [TARGET]

            def duplicate_sources(self, *args, **kwargs):
                return [copy.deepcopy(owner_pr)]

        reader = Reader(root, raw)
        spec = {'repo': 'a/b', 'source_prefixes': ['src/'], 'question': 'Check supported callers',
                'followup_import_context': True, 'followup_code_search': True}
        config = root / 'config.json'
        config.write_text(json.dumps({'objective': 'Read guarded source', 'queue_target': 4, 'repos': [spec]}))
        with (patch('kimi_scout_research.lesson_suggestions', return_value={'status': 'NO_MATCH'}),
              patch('kimi_scout_research.discussion_sources', return_value=[])):
            producer = research.ResearchProducer(root, config, context=reader)
            producer.lessons = []
            first = reader.source('a/b', REVISION, primary, start=1, max_lines=2)
            self.assertTrue(producer.emit('parent', producer.config['repos'][0], [first],
                                          'source_audit', source_ref=REVISION))
            with scout.connect(root) as db:
                db.execute("UPDATE jobs SET state='NEEDS_CONTEXT',finished=?,result=?",
                           (time.time(), json.dumps({'analysis': {'decision': 'needs_context',
                            'title': 'Inspect parent guard', 'next_check': REQUEST}})))
            reader.calls.clear()
            self.assertTrue(producer.followup(producer.config['repos'][0], {}))
        self.assertEqual(len(reader.calls), 2)
        self.assertTrue(all(c['path'] == TARGET and c.get('max_lines', 80) <= 80 for c in reader.calls))
        with scout.connect(root) as db:
            packets = [json.loads(r[0]) for r in db.execute('SELECT packet FROM jobs')]
        child = next(p for p in packets if p.get('research', {}).get('parent_job_id'))
        self.assertTrue(any('parent-guard' in s['text'] for s in child['sources']))
        self.assertTrue(any(s.get('requested_member_inventory') for s in child['sources']))
        self.assertTrue(any(s['url'] == owner_pr['url'] for s in child['sources']))
        bases = [s for s in child['sources'] if s.get('literal_base_member_context')]
        self.assertEqual(len(bases), 1)
        self.assertTrue(bases[0]['requested_definition_complete'])
        self.assertEqual(bases[0]['requested_definition']['name'], 'is_supported_config')
        self.assertTrue(all('resolved' not in s.get('requested_definition', {}) for s in bases))


if __name__ == '__main__':
    unittest.main()
