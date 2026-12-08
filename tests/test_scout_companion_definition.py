"""Explicit companion definitions retain decorators within the existing read cap."""
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import kimi_scout as scout
import kimi_scout_context as public
import kimi_scout_research as research
from tests.test_kimi_scout_research import Context


class CompanionDefinitionTests(unittest.TestCase):
    production = 'src/kernel.py'
    companion = 'tests/test_kernel.py'

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.pin = 'a' * 40
        self.raw = '\n' * 85 + '@cases([\n' + ''.join(
            f'    case({i}),\n' for i in range(30)
        ) + '])\n@skip_if(False)\ndef test_contract():\n    assert True\n' + '\n' * 100
        self.snapshot = {'commit': self.pin, 'files': [self.production, self.companion],
                         'blobs': {self.production: 'b' * 40,
                                   self.companion: hashlib.sha1(
                                       b'blob ' + str(len(self.raw.encode())).encode()
                                       + b'\0' + self.raw.encode()).hexdigest()}}
        self.packet = {'repo': 'a/b', 'sources': [{
            'url': f'https://raw.githubusercontent.com/a/b/{self.pin}/{self.production}',
            'text': '1: flag = "EXPECTED_DTYPE"',
        }]}
        self.request = '请求 definition(test_contract)（tests/test_kernel.py），检查完整参数化 EXPECTED_DTYPE'

    def read_test(self, request):
        ctx = public.PublicContext(self.root)
        with patch.object(ctx, 'snapshot', return_value=self.snapshot), patch.object(
            ctx, '_read', return_value=self.raw,
        ):
            return ctx.source('a/b', self.pin, **request)

    def test_explicit_test_definition_keeps_early_cases_and_complete_boundary(self):
        request = research.followup_test_request(self.packet, self.snapshot,
                                                {'next_check': self.request})
        source = self.read_test(request)
        self.assertTrue(source.get('requested_definition_complete'))
        self.assertIn('case(0)', source['text'])
        self.assertIn('assert True', source['text'])
        self.assertLessEqual(source['end_line'] - source['start_line'] + 1, 80)
        self.assertNotIn('exact_hint', request)

    def test_other_or_unseen_target_does_not_retarget_companion(self):
        for text in ['definition(kernel) in src/kernel.py EXPECTED_DTYPE',
                     'definition(test_contract) in tests/private.py EXPECTED_DTYPE']:
            with self.subTest(request=text):
                request = research.followup_test_request(self.packet, self.snapshot,
                                                        {'next_check': text})
                self.assertEqual(request['path'], self.companion)
                self.assertEqual(request['max_lines'], 80)
                self.assertNotIn('request_hints', request)

    def test_multiple_definitions_preserve_the_unique_named_test_request(self):
        text = 'definition(first) and definition(second) in tests/test_kernel.py'
        request = research.followup_test_request(self.packet, self.snapshot,
                                                {'next_check': text})
        self.assertEqual(request['path'], self.companion)
        self.assertEqual(request['max_lines'], 80)
        # The filename is unique; preserve both definition requests for the
        # reader rather than treating two symbols as two competing filenames.
        self.assertEqual(request['request_hints'], text)

    def test_unique_tree_test_precedes_companion_regardless_of_displayed_revision(self):
        target = 'tests/test_feature.py'
        self.snapshot['files'].append(target)
        self.packet['sources'].append({
            'url': f'https://raw.githubusercontent.com/a/b/{self.pin}/{target}',
            'text': '1: def test_contract(): pass',
        })
        request = research.followup_test_request(self.packet, self.snapshot,
            {'next_check': f'definition(test_contract) in {target}'})
        self.assertEqual(request['path'], target)
        self.assertEqual(request['request_hints'], f'definition(test_contract) in {target}')
        self.assertEqual(request['max_lines'], 80)
        self.packet['sources'][-1]['url'] = self.packet['sources'][-1]['url'].replace(
            self.pin, 'b' * 40)
        request = research.followup_test_request(self.packet, self.snapshot,
            {'next_check': f'definition(test_contract) in {target}'})
        # The observed current tree still admits this exact filename. The old
        # display's bytes are not evidence for the subsequently requested pin.
        self.assertEqual(request['path'], target)
        self.assertEqual(request['request_hints'], f'definition(test_contract) in {target}')

    def test_stale_display_does_not_supply_bytes_for_current_tree_test(self):
        target = 'tests/test_feature.py'
        raw = 'def test_contract():\n    assert "CURRENT"\n'
        self.snapshot['files'].append(target)
        self.snapshot['blobs'][target] = hashlib.sha1(
            b'blob ' + str(len(raw.encode())).encode() + b'\0' + raw.encode()).hexdigest()
        self.packet['sources'].append({
            'url': f'https://raw.githubusercontent.com/a/b/{"b" * 40}/{target}',
            'text': '1: def test_contract():\n2:     assert "STALE"',
        })
        request = research.followup_test_request(self.packet, self.snapshot,
            {'next_check': f'definition(test_contract) in {target}'})
        ctx = public.PublicContext(self.root)
        current_url = f'https://raw.githubusercontent.com/a/b/{self.pin}/{target}'

        def read(url, limit, *, authenticated):
            self.assertEqual(url, current_url)
            self.assertEqual(limit, public.RAW_LIMIT)
            self.assertFalse(authenticated)
            return raw

        with patch.object(ctx, 'snapshot', return_value=self.snapshot), patch.object(
            ctx, '_read', side_effect=read,
        ):
            source = ctx.source('a/b', self.pin, **request)
        self.assertEqual(source['url'], current_url)
        self.assertTrue(source['requested_definition_complete'])
        self.assertIn('"CURRENT"', source['text'])
        self.assertNotIn('"STALE"', source['text'])

    def test_ambiguous_displayed_basenames_keep_existing_fallback(self):
        for target in ['tests/a/test_feature.py', 'tests/b/test_feature.py']:
            self.snapshot['files'].append(target)
            self.packet['sources'].append({
                'url': f'https://raw.githubusercontent.com/a/b/{self.pin}/{target}',
                'text': '1: def test_contract(): pass',
            })
        request = research.followup_test_request(self.packet, self.snapshot,
            {'next_check': 'definition(test_contract) in test_feature.py'})
        self.assertEqual(request['path'], self.companion)
        self.assertNotIn('request_hints', request)

    def test_explicit_long_body_stays_incomplete_at_unchanged_cap(self):
        self.raw = '@cases([1])\ndef test_contract():\n' + '    value = 1\n' * 120
        self.snapshot['blobs'][self.companion] = public._git_blob_id(self.raw.encode("utf-8"))
        request = research.followup_test_request(self.packet, self.snapshot,
                                                {'next_check': self.request})
        source = self.read_test(request)
        self.assertFalse(source.get('requested_definition_complete', True))
        self.assertEqual(source['end_line'] - source['start_line'] + 1, 80)

    def test_emitted_followup_contains_complete_requested_companion(self):
        scout.initialize(self.root)
        cfg = self.root / 'config.json'
        spec = {'repo': 'a/b', 'source_prefixes': ['src/'], 'question': 'Check contracts',
                'followup_import_context': True}
        cfg.write_text(json.dumps({'objective': 'Offline test', 'queue_target': 4,
                                   'repos': [spec]}))
        ctx = Context()
        calls = []
        ctx.snapshot = lambda *a, **kw: self.snapshot
        def source(repo, pin, path, hints='', **kwargs):
            calls.append(path)
            if path == self.companion:
                return self.read_test(dict(path=path, hints=hints, **kwargs))
            return dict(self.packet['sources'][0], total_lines=1)
        ctx.source = source
        ctx.cached_source_text = lambda *args: None
        producer = research.ResearchProducer(self.root, cfg, context=ctx)
        producer.emit('root', spec, self.packet['sources'], 'source_audit')
        with scout.connect(self.root) as db:
            root = db.execute('SELECT id FROM jobs').fetchone()[0]
            analysis = {'decision': 'needs_context', 'title': 'Companion contract',
                        'next_check': self.request, 'hypothesis': 'EXPECTED_DTYPE boundary'}
            db.execute('UPDATE jobs SET state=?,result=? WHERE id=?',
                       ('NEEDS_CONTEXT', json.dumps({'analysis': analysis}), root))
        with patch.object(research, 'import_requests', return_value=[
            {'path': self.companion, 'start': 106, 'max_lines': 80},
        ]):
            self.assertTrue(producer.followup(spec, {}))
        with scout.connect(self.root) as db:
            packets = [json.loads(x[0]) for x in db.execute('SELECT packet FROM jobs')]
        child = next(p for p in packets if p.get('research', {}).get('parent_job_id') == root)
        selected = [s for s in child['sources'] if s['url'].endswith(self.companion)]
        self.assertEqual(len(selected), 1)
        self.assertTrue(selected[0].get('requested_definition_complete'))
        self.assertIn('case(0)', selected[0]['text'])
        self.assertLessEqual(len(calls), 2)


if __name__ == '__main__':
    unittest.main()
