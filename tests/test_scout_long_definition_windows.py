"""Complete a bounded explicit declaration without borrowing another read slot."""
import ast
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import kimi_scout as scout
from kimi_scout_context import PublicContext
from kimi_scout_research import ResearchProducer
import scout_requested_definition as definitions


class LongDefinitionTests(unittest.TestCase):
    def setUp(self):
        self.repo, self.pin, self.path = 'public/project', 'a' * 40, 'src/config.py'
        self.url = f'https://raw.githubusercontent.com/{self.repo}/{self.pin}/{self.path}'
        self.raw = ('raise AssertionError("cached target must never execute")\n'
                    'class LayerConfig:\n    def __init__(\n        self,\n'
                    + ''.join(f'        option{i}=None,\n' for i in range(48))
                    + '    ):\n        self.visible = 1\n' + '        # body detail\n' * 140
                    + '        self.final_marker = 7\n')
        self.bind()
        self.packet = dict(repo=self.repo, sources=[dict(url=self.url, text='2: class LayerConfig:',
                                                       start_line=2, end_line=2, truncated=True)])
        self.analysis = dict(next_check='definition(LayerConfig.__init__) in config.py',
                             decision='needs_context', title='Read the complete configuration constructor',
                             hypothesis='The body has not been supplied.', evidence=[])
        self.calls = []

    def bind(self):
        body = self.raw.encode()
        self.snapshot = dict(commit=self.pin, files=[self.path, 'tests/test_config.py'],
                             blobs={self.path: hashlib.sha1(b'blob '+str(len(body)).encode()+b'\0'+body).hexdigest()})
        companion = b'# optional companion test, not the requested body\n'
        self.snapshot['blobs']['tests/test_config.py'] = hashlib.sha1(
            b'blob '+str(len(companion)).encode()+b'\0'+companion).hexdigest()
        self.target = ast.parse(self.raw).body[1].body[0]

    def cached(self, *identity):
        self.calls.append(identity)
        return self.raw if identity == (self.repo, self.pin, self.path) else None

    def select(self, request=None):
        return definitions.cached_long_definition_requests(
            self.packet, self.snapshot, self.analysis if request is None else {'next_check': request}, self.cached)

    def test_cached_target_uses_two_verified_contiguous_windows(self):
        requests = self.select()
        self.assertEqual(len(requests), 2)
        self.assertEqual(self.calls, [(self.repo, self.pin, self.path)])
        self.assertEqual(requests[0]['start'], self.target.lineno)
        self.assertEqual(requests[0]['start']+requests[0]['max_lines'], requests[1]['start'])
        self.assertEqual(requests[1]['start']+requests[1]['max_lines']-1, self.target.end_lineno)
        self.assertTrue(all(r['max_lines'] <= 120 for r in requests))

    def test_unchanged_cross_revision_window_still_requests_full_method(self):
        old = 'b' * 40
        self.packet['sources'][0].update(
            url=self.url.replace(self.pin, old),
            total_lines=len(self.raw.splitlines()),
        )
        def cached(repo, commit, path):
            self.calls.append((repo, commit, path))
            return self.raw if (repo, commit, path) == (self.repo, old, self.path) else None
        requests = definitions.cached_long_definition_requests(
            self.packet, self.snapshot, self.analysis, cached)
        self.assertEqual(len(requests), 2)
        self.assertEqual(self.calls, [(self.repo, old, self.path)])
        self.assertEqual(requests[0]['start'], self.target.lineno)
        self.assertEqual(requests[-1]['start']+requests[-1]['max_lines']-1,
                         self.target.end_lineno)

    def test_fully_shown_fragments_abstain_but_partial_last_line_does_not(self):
        requests = self.select()
        lines = self.raw.splitlines()
        self.packet['sources'] = [dict(url=self.url, start_line=r['start'], end_line=r['start']+r['max_lines']-1,
            text='\n'.join(f'{n}: {lines[n-1]}' for n in range(r['start'], r['start']+r['max_lines']))) for r in requests]
        self.assertEqual(self.select(), [])
        self.packet['sources'][-1]['text'] = self.packet['sources'][-1]['text'][:-1]
        self.assertEqual(len(self.select()), 2)

    def test_mixed_malformed_and_explicit_ranges_retain_existing_selectors(self):
        for request in (None, 'references(LayerConfig.__init__)', 'definition(LayerConfig.__init__',
                        'definition(LayerConfig.__init__) references(other)',
                        'definition(LayerConfig.__init__) definition(other)',
                        'definition(LayerConfig.__init__) before line 140',
                        'definition(LayerConfig.__init__) lines 140-190',
                        'definition(LayerConfig.__init__) 查看140–190行',
                        'definition(LayerConfig.__init__) in missing.py'):
            with self.subTest(request=request):
                value = {'next_check': request}
                self.assertEqual(definitions.cached_long_definition_requests(self.packet, self.snapshot, value, self.cached), [])

    def test_missing_drifted_and_ambiguous_cache_never_supply_a_body(self):
        for raw in (None, self.raw+'# drift\n', 'x'*1_000_001):
            self.assertEqual(definitions.cached_long_definition_requests(
                self.packet, self.snapshot, self.analysis, lambda *args: raw), [])
        self.raw += self.raw
        self.bind()
        self.assertEqual(self.select(), [])

    def test_short_or_over_budget_target_does_not_displace_the_old_route(self):
        for count in (10, 250):
            self.raw = ('raise AssertionError("do not execute")\nclass LayerConfig:\n'
                        '    def __init__(self):\n'+'        # detail\n'*count+'        self.final_marker = 7\n')
            self.bind()
            self.assertEqual(self.select(), [])
        self.raw = ('raise AssertionError("do not execute")\nclass LayerConfig:\n'
                    '    def __init__(self):\n        self.description = "'+'x'*10000+'"\n'
                    +'        # detail\n'*140+'        self.final_marker = 7\n')
        self.bind()
        self.assertEqual(self.select(), [])

    def test_emitted_packet_retains_every_requested_constructor_line(self):
        self.assert_emitted_packet_retains_every_requested_constructor_line()

    def test_cross_revision_emitted_packet_retains_requested_body(self):
        old = 'b' * 40
        self.packet['sources'][0].update(
            url=self.url.replace(self.pin, old), total_lines=len(self.raw.splitlines()))
        cached = self.cached
        def read(repo, commit, path):
            if (repo, commit, path) == (self.repo, old, self.path):
                self.calls.append((repo, commit, path))
                return self.raw
            return cached(repo, commit, path)
        self.cached = read
        self.assert_emitted_packet_retains_every_requested_constructor_line()

    def assert_emitted_packet_retains_every_requested_constructor_line(self):
        owner = self

        class Reader(PublicContext):
            def snapshot(self, repo, ref='main'):
                return owner.snapshot

            def cached_source_text(self, *identity):
                return owner.cached(*identity)

            def _source_text(self, repo, blob, url):
                if url == owner.url:
                    return owner.raw, 'closed-native-fixture'
                return '# optional companion test, not the requested body\n', 'closed-native-fixture'

            def _read(self, *args, **kwargs):
                raise AssertionError('No network, credentials or target execution')

            def duplicate_sources(self, *args, **kwargs):
                return []

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scout.initialize(root)
            config = root/'config.json'
            config.write_text(json.dumps(dict(objective='Read the explicit evidence target', queue_target=4,
                                             repos=[dict(repo=self.repo, source_prefixes=['src/'], question='Check configuration')])))
            reader = Reader(root)
            with patch('kimi_scout_research.lesson_suggestions', return_value={'status': 'NO_MATCH'}):
                producer = ResearchProducer(root, config, context=reader)
                producer.lessons = []
                spec = producer.config['repos'][0]
                self.assertTrue(producer.emit('parent', spec, self.packet['sources'], 'source_audit'))
                with scout.connect(root) as db:
                    db.execute("UPDATE jobs SET state='NEEDS_CONTEXT',finished=?,result=?",
                               (time.time(), json.dumps({'analysis': self.analysis})))
                with patch.object(reader, 'source', wraps=reader.source) as reads:
                    self.assertTrue(producer.followup(spec, {}))
                self.assertEqual(reads.call_count, 2)
            with scout.connect(root) as db:
                packets = [json.loads(row[0]) for row in db.execute('SELECT packet FROM jobs')]
            child = next(p for p in packets if p.get('research', {}).get('parent_job_id'))
            shown = set(line for s in child['sources'] if s['url'] == self.url for line in s['text'].splitlines())
            lines = self.raw.splitlines()
            for number in range(self.target.lineno, self.target.end_lineno+1):
                self.assertTrue(f'{number}: {lines[number-1]}' in shown, f'Requested source line{number} was not delivered')
            self.assertLessEqual(len((scout.SYSTEM+scout.dumps(child)).encode()), scout.MAX_INPUT_BYTES)
            self.assertTrue(all(call.kwargs.get('max_lines', 120) <= 120 for call in reads.call_args_list))


if __name__ == '__main__':
    unittest.main()
