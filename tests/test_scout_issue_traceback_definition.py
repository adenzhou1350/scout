"""Literal frames choose current declarations, never historical line offsets."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import kimi_scout as scout
import kimi_scout_context as context
import kimi_scout_research as research

from tests.test_kimi_scout_research import Context

REPO = 'owner/project'
PATH = 'pkg/linear/scaled_mm/ops.py'
WRONG = 'pkg/linear/other/ops.py'
FRAME = 'linear/scaled_mm/ops.py:17 apply_weights'


class TracebackDefinitionTests(unittest.TestCase):
    def page(self, temporary, body):
        reader = context.PublicContext(Path(temporary) / 'public')
        api = 'https://api.github.com/repos/' + REPO
        def fetch(url, **unused):
            return json.dumps({'private':False, 'full_name':REPO, 'visibility':'public'} if url == api else
                              [{'number':1, 'title':'ops.py failure', 'body':body, 'updated_at':'now'}])
        with patch.object(context.scout, 'fetch', side_effect=fetch):
            item = reader.issue_page(REPO)[0]
        return reader, item

    def test_compact_frame_metadata_is_bounded_and_literal(self):
        with tempfile.TemporaryDirectory() as temporary:
            body = ('  ' + FRAME + '\r\n  ... ' + FRAME + '\n'
                    '/tmp/unsafe.py:1 run\nhttp://invalid/src/a.py:1 run\n'
                    'src/../unsafe.py:1 run\nsrc/invalid.py:0 run\nsrc/invalid.py:1 <module>\n')
            _, item = self.page(temporary, body)
            self.assertEqual(item.get('source_traceback_hints'),
                             [{'path':'linear/scaled_mm/ops.py', 'name':'apply_weights'}])
            _, item = self.page(temporary, '\n'.join(f'src/a{i}.py:1 run' for i in range(20)))
            self.assertEqual(len(item['source_traceback_hints']), 8)
            _, item = self.page(temporary, 'x' * 16000 + '\nsrc/late.py:1 run')
            self.assertEqual(item['source_traceback_hints'], [])

    def test_clipped_frame_selects_the_current_function_without_an_extra_read(self):
        with tempfile.TemporaryDirectory() as temporary:
            body = 'environment\n' * 700 + '\n  ' + FRAME + '\n' + 'trailer\n' * 700
            reader, item = self.page(temporary, body)
            self.assertNotIn(FRAME, item['body'])
            raw = '# header\n' * 210 + 'def apply_weights(x):\n    return x + 1\n'
            fake = Context()
            fake.snapshot = lambda *a, **k: {'commit':'a'*40, 'files':[WRONG, PATH]}
            fake.issue_page = lambda *a, **k: [item]
            calls = []
            def source(repo, commit, path, **kwargs):
                calls.append((path, kwargs))
                url = f'https://raw.githubusercontent.com/{repo}/{commit}/{path}'
                with patch.object(reader, 'source_body', return_value=(url, raw)):
                    return reader.source(repo, commit, path, **kwargs)
            fake.source = source
            root = Path(temporary) / 'run'
            scout.initialize(root)
            cfg = Path(temporary) / 'config.json'
            cfg.write_text(json.dumps({'objective':'Observe source', 'queue_target':4, 'repos':[
                {'repo':REPO, 'source_prefixes':['pkg/'], 'question':'Check the reported caller'}]}))
            producer = research.ResearchProducer(root, cfg, context=fake)
            producer.lessons = []
            with patch.object(research, 'lesson_suggestions', return_value={'status':'NO_MATCH'}):
                self.assertTrue(producer.issue(producer.config['repos'][0], {}))
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][0], PATH)
            with scout.connect(root) as db:
                packet = json.loads(db.execute('SELECT packet FROM jobs').fetchone()[0])
            selected = packet['sources'][1]
            self.assertEqual(selected.get('requested_definition'),
                             {'name':'apply_weights', 'start_line':211, 'end_line':212})
            self.assertIn('211: def apply_weights(x):', selected['text'])
            self.assertLessEqual(len(scout.build_prompt(scout.dumps(packet)).encode()), scout.MAX_INPUT_BYTES)

    def test_frame_requires_an_exact_or_unique_observed_path_and_literal_name(self):
        snapshot = {'files':[PATH, WRONG]}
        resolve = research.issue_traceback_definition_request
        self.assertEqual(resolve(snapshot, PATH, [{'path':'linear/scaled_mm/ops.py',
                                                  'name':'apply_weights'}]), 'definition(apply_weights)')
        for frames in (None, {}, [None], [{'path':'ops.py', 'name':'run'}],
                       [{'path':'/tmp/' + PATH, 'name':'run'}],
                       [{'path':'../' + PATH, 'name':'run'}],
                       [{'path':WRONG, 'name':'run'}],
                       [{'path':PATH, 'name':'run) references(secret'}]):
            self.assertIsNone(resolve(snapshot, PATH, frames), frames)
        self.assertIsNone(resolve({'files':[PATH, 'other/' + PATH]}, PATH,
                                  [{'path':'linear/scaled_mm/ops.py', 'name':'run'}]))

    def select(self, temporary, raw, hints='ops.py failure', frames=None):
        reader = context.PublicContext(Path(temporary) / 'source')
        fake = Context()
        calls = []
        def source(repo, commit, path, **kwargs):
            calls.append((path, kwargs))
            url = f'https://raw.githubusercontent.com/{repo}/{commit}/{path}'
            with patch.object(reader, 'source_body', return_value=(url, raw)):
                return reader.source(repo, commit, path, **kwargs)
        fake.source = source
        root = Path(temporary) / 'run'
        scout.initialize(root)
        cfg = Path(temporary) / 'config.json'
        cfg.write_text(json.dumps({'objective':'Observe source', 'queue_target':4, 'repos':[
            {'repo':REPO, 'source_prefixes':['pkg/'], 'question':'Check the reported caller'}]}))
        producer = research.ResearchProducer(root, cfg, context=fake)
        selected = producer.issue_source(producer.config['repos'][0],
            {'commit':'a'*40, 'files':[PATH, WRONG]}, [PATH, WRONG], hints,
            traceback_hints=frames if frames is not None else [{'path':PATH, 'name':'apply_weights'}])
        return selected, calls

    def test_missing_or_ambiguous_definition_does_not_substitute_another_backend(self):
        for raw in ('# no matching declaration\n' * 220,
                    ('class A:\n    def apply_weights(self):\n        return 1\n'
                     'class B:\n    def apply_weights(self):\n        return 2\n')):
            with self.subTest(raw=raw[:30]), tempfile.TemporaryDirectory() as temporary:
                selected, calls = self.select(temporary, raw)
                self.assertNotIn('requested_definition', selected)
                self.assertEqual([path for path, _ in calls], [PATH])
                self.assertTrue(selected['url'].endswith('/' + PATH))

    def test_explicit_inline_definition_keeps_precedence_and_long_body_keeps_line_cap(self):
        raw = ('# header\n' * 210 + 'def explicit():\n    return 1\n'
               'def apply_weights():\n' + '    x = 1\n' * 200)
        with tempfile.TemporaryDirectory() as temporary:
            selected, calls = self.select(temporary, raw, hints='Inspect `explicit()`')
            self.assertEqual(selected['requested_definition']['name'], 'explicit')
            self.assertNotIn('issue_traceback_routing', selected)
            self.assertEqual(len(calls), 1)
        with tempfile.TemporaryDirectory() as temporary:
            selected, calls = self.select(temporary, raw)
            self.assertEqual(selected['requested_definition']['name'], 'apply_weights')
            self.assertFalse(selected['requested_definition_complete'])
            self.assertLessEqual(selected['end_line'] - selected['start_line'] + 1, 120)
            self.assertEqual(len(calls), 1)


if __name__ == '__main__':
    unittest.main()
