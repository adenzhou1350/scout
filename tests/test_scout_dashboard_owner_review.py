"""Exact-source owner decisions are separate from historical model analysis."""
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
from contextlib import closing
from unittest.mock import patch
from urllib.request import urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import kimi_scout as scout
import kimi_scout_dashboard as dashboard


class OwnerReviewDashboardTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        scout.initialize(self.root)
        self.packet = dict(name='original context question', repo='public/project',
                           question='Inspect supported caller', sources=[dict(
                               url='https://raw.githubusercontent.com/public/project/' + 'b' * 40 + '/module.py',
                               text='synthetic = True')])
        self.identity = scout.enqueue(self.root, self.packet)
        self.analysis = dict(title='Unverified hypothesis', decision='needs_context')
        with closing(sqlite3.connect(self.root / 'scout.sqlite')) as db:
            with db:
                db.execute('UPDATE jobs SET state=?,result=? WHERE id=?',
                           ('NEEDS_CONTEXT', json.dumps(dict(analysis=self.analysis)), self.identity))
        self.inbox = dashboard.Inbox(self.root)
        self.queue = self.root / 'delivery' / 'delivery.sqlite'

    def add_review(self, identity='a' * 24, **changes):
        self.queue.parent.mkdir(exist_ok=True)
        record = dict(reason='Supported caller not demonstrated',
                      reopen_when='An exact supported caller fails',
                      evidence_url='https://github.com/public/project/blob/' + 'b' * 40 + '/module.py#L1-L2')
        values = dict(source_job_id=self.identity, repo='public/project',
                      state='OWNER_PARKED', result=json.dumps(dict(owner_disposition=record)), updated_at=1)
        values.update(changes)
        with closing(sqlite3.connect(self.queue)) as db:
            with db:
                db.execute('CREATE TABLE IF NOT EXISTS delivery (id TEXT PRIMARY KEY, source_job_id TEXT, '
                           'repo TEXT, state TEXT, result TEXT, updated_at REAL)')
                db.execute('INSERT INTO delivery VALUES (?,?,?,?,?,?)',
                           (identity, *[values[k] for k in ('source_job_id', 'repo', 'state', 'result', 'updated_at')]))
        return record

    def review(self):
        value = self.inbox.detail(self.identity)
        self.assertIn('current_owner_review', value)
        return value['current_owner_review']

    def test_missing_queue_and_unreviewed_intake_do_not_invent_a_decision(self):
        self.assertIsNone(self.review())
        self.assertFalse(self.queue.parent.exists())
        self.add_review(state='OWNER_REVIEW_REQUIRED')
        self.assertIsNone(self.review())

    def test_real_http_detail_keeps_analysis_and_both_databases_unchanged(self):
        record = self.add_review()
        before = {p: p.read_bytes() for p in (self.root / 'scout.sqlite', self.queue)}
        server = dashboard.make_server(self.root, port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urlopen(f'http://127.0.0.1:{server.server_port}/api/jobs/{self.identity}', timeout=3) as response:
                value = json.load(response)
        finally:
            server.shutdown(); server.server_close(); thread.join(timeout=3)
        self.assertIn('current_owner_review', value)
        self.assertEqual(value['current_owner_review']['items'][0]['reason'], record['reason'])
        self.assertEqual(value['job']['state'], 'NEEDS_CONTEXT')
        self.assertEqual(value['analysis'], self.analysis)
        self.assertEqual(value['packet'], self.packet)
        self.assertEqual({p: p.read_bytes() for p in before}, before)

    def test_unrelated_source_repository_and_invalid_records_stay_unavailable(self):
        for index, change in enumerate([
            dict(source_job_id='c' * 24), dict(repo='other/project'),
            dict(result='not json'), dict(result='{}'),
            dict(result=json.dumps(dict(owner_disposition=dict(reason='missing proof')))),
            dict(result=json.dumps(dict(owner_disposition=dict(
                reason='Unpinned', reopen_when='Need evidence',
                evidence_url='https://github.com/public/project/blob/main/module.py')))),
        ]):
            self.add_review(identity=f'{index:024x}', **change)
        self.assertIsNone(self.review())
        self.queue.write_bytes(b'invalid optional database')
        self.assertIsNone(self.review())
        self.assertEqual(self.queue.read_bytes(), b'invalid optional database')

    def test_rows_are_bounded_and_mark_truncation_without_history_fanout(self):
        for index in range(5):
            self.add_review(identity=f'{index:024x}', updated_at=index)
        result = self.review()
        self.assertEqual(len(result['items']), 3)
        self.assertTrue(result['truncated'])
        self.assertEqual([r['id'] for r in result['items']], [f'{i:024x}' for i in (4, 3, 2)])
        with patch.object(dashboard, 'current_owner_review', side_effect=AssertionError('history fanout'), create=True):
            self.assertEqual(self.inbox.state()['summary']['counts'], {'NEEDS_CONTEXT': 1})


if __name__ == '__main__':
    unittest.main()
