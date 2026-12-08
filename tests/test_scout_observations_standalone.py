"""A copied owner reader works without importing the production Scout library."""
import contextlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import kimi_scout as scout


class StandaloneObservationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.script = self.root / 'reader.py'
        original = Path(__file__).resolve().parents[1] / 'scripts/scout_observations.py'
        self.script.write_bytes(original.read_bytes())

    def call(self, *args):
        done = subprocess.run([sys.executable, '-X', 'utf8', '-I', '-B', str(self.script), *args],
                              cwd=self.root, env=dict(os.environ, PYTHONPATH=''),
                              capture_output=True, timeout=10)
        # Decode in this thread: a reader-thread exception must fail the test.
        done.stdout = done.stdout.decode('utf-8')
        done.stderr = done.stderr.decode('utf-8')
        return done

    def test_only_copied_file_reads_real_queue_without_scout_imports_or_mutation(self):
        run = self.root / 'queue'
        scout.initialize(run)
        with contextlib.closing(sqlite3.connect(run / 'scout.sqlite')) as db, db:
            db.execute('INSERT INTO jobs(id,name,packet,state,created,finished,charge,result) '
                       'VALUES(?,?,?,?,?,?,?,?)', ('one', 'o/r:one',
                       json.dumps({'repo': 'o/r', 'sources': [{'text': 'PRIVATE_SOURCE'}]}),
                       'REVIEW', 1, 2, 42,
                       json.dumps({'analysis': {'title': '新证据'}, 'reasoning': 'PRIVATE_REASONING'})))
        before = scout.observations(run)
        done = self.call('--root', str(run))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout), before)
        self.assertEqual(scout.observations(run), before)
        self.assertNotIn('PRIVATE_', done.stdout)
        self.assertFalse((self.root / 'kimi_scout.py').exists())

    def test_missing_root_and_invalid_limits_never_initialize_a_queue(self):
        missing = self.root / 'absent'
        for args in ((), ('--limit', '51'), ('--since', 'nan')):
            with self.subTest(args=args):
                done = self.call('--root', str(missing), *args)
                self.assertEqual(done.returncode, 2)
                self.assertEqual(done.stdout, '')
                self.assertFalse(missing.exists())


if __name__ == '__main__':
    unittest.main()
