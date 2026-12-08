"""An empty frame must not be confused with no findings or a broken worker."""
import contextlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from scripts.kimi_scout_shadow import source_audit_supply


class SourceAuditSupplyTests(unittest.TestCase):
    def setUp(self):
        self.temporary=tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root=Path(self.temporary.name)
        # Deliberately no state/result/shadow table: the reader cannot inspect
        # model outcomes or pretend to validate a predecision binding here.
        with contextlib.closing(sqlite3.connect(self.root/'scout.sqlite')) as db:
            db.execute('CREATE TABLE jobs (created REAL, packet TEXT)')
            db.execute('CREATE INDEX scout_jobs_created ON jobs(created)')
            rows=[(5,'a/one','source_audit'),(10,'a/one','source_audit'),
                  (11,'a/one','source_audit'),(12,'a/one','source_audit'),
                  (13,'a/one','issue_triage'),(8,'b/two','source_audit'),
                  (14,'b/two','issue_triage'),(15,'b/two','source_followup'),
                  (16,'b/two','reproduction_plan'),(17,'b/two','x'*100000),
                  (18,'other/repo','source_audit')]
            db.executemany('INSERT INTO jobs VALUES (?,?)',
                [(at,json.dumps({'repo':repo,'research':{'stage':stage},'sources':['not returned']}))
                 for at,repo,stage in rows])
            db.commit()

    def test_supply_differs_from_issue_and_followup_activity_without_outcomes(self):
        value=source_audit_supply(self.root,created_after=10,repositories=['a/one','b/two','c/empty'])
        a,b,c=(value['repositories'][repo] for repo in ('a/one','b/two','c/empty'))
        self.assertEqual(a['status'],'SOURCE_AUDITS_PRESENT')
        self.assertEqual(a['after_cutoff_by_stage']['source_audit'],
                         {'count':2,'first_created':11,'last_created':12})
        self.assertEqual(a['last_prior_source_audit_created'],10)
        self.assertEqual(b['status'],'NO_POST_CUTOFF_SOURCE_AUDITS')
        self.assertEqual(set(b['after_cutoff_by_stage']),
                         {'issue_triage','source_followup','reproduction_plan','other'})
        self.assertEqual(b['last_prior_source_audit_created'],8)
        self.assertEqual(c['after_cutoff_by_stage'],{})
        self.assertIsNone(c['last_prior_source_audit_created'])
        self.assertNotIn('not returned',json.dumps(value))
        self.assertLess(len(json.dumps(value)),3000)

    def test_repository_set_is_deterministic_and_database_bytes_stay_unchanged(self):
        path=self.root/'scout.sqlite';before=path.read_bytes()
        a=source_audit_supply(self.root,created_after=10,repositories=['b/two','a/one','a/one'])
        b=source_audit_supply(self.root,created_after=10,repositories=['a/one','b/two'])
        self.assertEqual(a,b)
        self.assertEqual(path.read_bytes(),before)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()),['scout.sqlite'])

    def test_invalid_cutoff_fails_before_opening_database(self):
        for cutoff in (True,-1,float('nan'),float('inf'),'10',None):
            with self.subTest(cutoff=cutoff),self.assertRaises(ValueError):
                source_audit_supply(self.root/'absent',created_after=cutoff,repositories=['a/one'])

    def test_invalid_repository_frame_fails_before_opening_database(self):
        for repos in ([],None,'a/one',['../one'],['a/..'],['a/one?bad'],['a/one']*65,[False]):
            with self.subTest(repos=repos),self.assertRaises(ValueError):
                source_audit_supply(self.root/'absent',created_after=10,repositories=repos)

    def test_missing_database_is_not_created_or_reported_as_empty_supply(self):
        missing=self.root/'missing'
        with self.assertRaises(FileNotFoundError):
            source_audit_supply(missing,created_after=10,repositories=['a/one'])
        self.assertFalse(missing.exists())


if __name__=='__main__':
    unittest.main()
