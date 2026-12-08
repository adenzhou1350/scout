"""A literal focused tail can outrank environment boilerplate, not another backend."""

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
ENV = 'pkg/collect_env.py'
TARGET = 'pkg/quantization/mxfp4.py'


class ScopedIssueTailTests(unittest.TestCase):
    def produce(self, temporary, body, files):
        reader = context.PublicContext(Path(temporary) / 'public')
        api = 'https://api.github.com/repos/' + REPO
        with patch.object(context.scout, 'fetch', side_effect=lambda url, **kwargs: json.dumps(
            {'private': False, 'full_name': REPO, 'visibility': 'public'} if url == api else
            [{'number': 1, 'title': 'MXFP4 reload failure', 'body': body, 'updated_at': 'now'}],
        )):
            item = reader.issue_page(REPO)[0]
        fake = Context()
        fake.snapshot = lambda *a, **kw: {'commit': 'a' * 40, 'files': files}
        fake.issue_page = lambda *a, **kw: [item]
        calls = []
        raw = '# header\n' * 210 + 'class Mxfp4MoEMethod:\n    def _setup_kernel(self):\n        return 1\n'
        def source(repo, commit, path, **kwargs):
            calls.append((path, kwargs))
            url = f'https://raw.githubusercontent.com/{repo}/{commit}/{path}'
            with patch.object(reader, 'source_body', return_value=(url, raw)):
                return reader.source(repo, commit, path, **kwargs)
        fake.source = source
        root = Path(temporary) / 'run'
        scout.initialize(root)
        config = Path(temporary) / 'config.json'
        config.write_text(json.dumps({'objective': 'Read the reported source', 'queue_target': 4, 'repos': [{
            'repo': REPO, 'source_prefixes': ['pkg/quantization/'], 'question': 'Inspect the failure',
        }]}))
        producer = research.ResearchProducer(root, config, context=fake)
        producer.lessons = []
        with patch.object(research, 'lesson_suggestions', return_value={'status': 'NO_MATCH'}):
            self.assertTrue(producer.issue(producer.config['repos'][0], {}))
        with scout.connect(root) as db:
            packet = json.loads(db.execute('SELECT packet FROM jobs').fetchone()[0])
        self.assertEqual(len(calls), 1)
        self.assertLessEqual(len(scout.build_prompt(scout.dumps(packet)).encode()), scout.MAX_INPUT_BYTES)
        return item, packet, calls

    def test_long_environment_report_selects_named_scope_and_complete_method_once(self):
        with tempfile.TemporaryDirectory() as temporary:
            body = 'collect_env.py output\n' + 'environment\n' * 2000 + (
                '\nInspect `quantization/mxfp4.py`: `Mxfp4MoEMethod._setup_kernel` is involved.\n')
            item, packet, calls = self.produce(temporary, body, [ENV, TARGET])
        self.assertEqual(calls[0][0], TARGET)
        self.assertEqual(item['source_path_hints'], [])
        self.assertEqual(item['source_tail_path_hints'], ['quantization/mxfp4.py'])
        self.assertEqual(calls[0][1]['request_hints'], 'definition(Mxfp4MoEMethod._setup_kernel)')
        selected = packet['sources'][1]
        self.assertTrue(selected['requested_definition_complete'])
        self.assertIn('212:     def _setup_kernel(self):', selected['text'])
        self.assertLessEqual(len(item['body']), 5000)

    def test_ambiguous_scoped_tail_keeps_existing_selection(self):
        with tempfile.TemporaryDirectory() as temporary:
            other = 'pkg/quantization/other.py'
            body = 'collect_env.py output\n' + 'environment\n' * 2000 + (
                '\nInspect `quantization/mxfp4.py` or `quantization/other.py`.\n')
            _, packet, calls = self.produce(temporary, body, [ENV, TARGET, other])
        self.assertEqual(calls[0][0], ENV)
        self.assertNotIn('source_path_routing', packet['sources'][0])

    def test_visible_scoped_source_is_not_replaced_by_tail(self):
        with tempfile.TemporaryDirectory() as temporary:
            head = 'pkg/quantization/a_head.py'
            tail = 'pkg/quantization/z_tail.py'
            body = f'Error in `{head}`\n' + 'environment\n' * 2000 + f'\nAlso see `{tail}`\n'
            _, _, calls = self.produce(temporary, body, [ENV, head, tail])
        self.assertEqual(calls[0][0], head)

    def test_foreign_or_unresolved_tail_does_not_expand_source_scope(self):
        with tempfile.TemporaryDirectory() as temporary:
            body = 'collect_env.py output\n' + 'environment\n' * 2000 + (
                '\n`https://evil.invalid/quantization/mxfp4.py` `../quantization/mxfp4.py`\n')
            _, _, calls = self.produce(temporary, body, [ENV, TARGET])
        self.assertEqual(calls[0][0], ENV)


if __name__ == '__main__':
    unittest.main()
