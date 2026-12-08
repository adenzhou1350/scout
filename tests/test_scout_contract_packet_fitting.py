"""Complete code must survive compacting optional search snippets."""

import json
import sys
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import kimi_scout as scout
import test_scout_contract_cases as fixtures


class ContractSearchFittingTests(unittest.TestCase):
    setUp = fixtures.ContractCasesTests.setUp
    jobs = fixtures.ContractCasesTests.jobs

    def related(self):
        return [
            {
                'url': f'https://github.com/a/b/pull/{number}',
                'text': 'Existing author work\n' + ('long unverified search snippet ' * 70),
                'truncated': True,
                'is_pr': True,
                'search_exhaustive': False,
                'search_query': 'repo:a/b in:title,body "Weights" "load"',
                'observed_report_kind': 'pull_request',
                'observed_report_state': 'open',
                'observed_report_state_reason': None,
                'lifecycle_observed_at': 1234,
                'lifecycle_scope': 'Search-result observation only; closed does not prove a fix or merge. Check linked work and current source.',
            }
            for number in range(1, 6)
        ]

    def test_search_body_can_shrink_without_losing_complete_code_or_pr_identity(self):
        self.context.visible = 'return ' + repr('required contract body ' * 48)
        original = self.context.source
        required = []

        def record(*args, **kwargs):
            source = original(*args, **kwargs)
            required.append(deepcopy(source))
            return source

        self.context.source = record
        related = self.related()
        self.context.duplicate_sources = lambda *args, **kwargs: deepcopy(related)
        with patch.object(scout, 'MAX_INPUT_BYTES', 14000):
            self.assertTrue(self.producer.contract_audit(self.spec, {}))
            packet = json.loads(self.jobs()[0]['packet'])
            self.assertLessEqual(len(scout.build_prompt(scout.dumps(packet)).encode()), 14000)
        for source in required:
            self.assertIn(source, packet['sources'])
        title_only = 0
        for expected in related:
            stored = next(row for row in packet['sources'] if row['url'] == expected['url'])
            self.assertTrue(stored['text'].startswith('Existing author work'))
            title_only += stored['text'] == 'Existing author work'
            self.assertTrue(stored['truncated'])
            self.assertEqual({k:v for k,v in stored.items() if k not in {'text','_scout_pretrim_sha256'}},
                             {k:v for k,v in expected.items() if k != 'text'})
        self.assertGreaterEqual(title_only, 1)

    def test_unshrinkable_search_identity_still_blocks_instead_of_hiding_it(self):
        self.context.visible = 'return ' + repr('required contract body ' * 48)
        related = self.related()
        self.context.duplicate_sources = lambda *args, **kwargs: deepcopy(related)
        with patch.object(scout, 'MAX_INPUT_BYTES', 10000):
            progress = {}
            self.assertFalse(self.producer.contract_audit(self.spec, progress))
        self.assertEqual(self.jobs(), [])
        self.assertEqual(progress['contract_case_waits']['weights-dispatch']['reason'],
                         'incomplete_contract_packet')
