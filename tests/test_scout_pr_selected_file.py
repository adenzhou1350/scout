"""Immutable selected-file evidence after the real compare API exceeds budget."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import kimi_scout as scout
from kimi_scout_context import PublicContext
from scout_pr_revision import pr_revision_sources

REPO = 'a/b'
API = 'https://api.github.com/repos/' + REPO
BASE, HEAD, MERGE = 'a' * 40, 'b' * 40, 'c' * 40
COMPARE = API + '/compare/' + BASE + '...' + HEAD
RAW = 'https://raw.githubusercontent.com/' + REPO + '/'


class SelectedFileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.context = PublicContext(self.tmp.name, github_auth=True)
        self.sources = [
            {'url': RAW + BASE + '/' + name, 'text': 'prior source'}
            for name in ('src/first.py', 'src/second.py')
        ]
        self.pr = {'number': 42, 'html_url': 'https://github.com/a/b/pull/42',
                   'base': {'sha': BASE, 'repo': {'full_name': REPO}},
                   'head': {'sha': HEAD, 'repo': {'full_name': 'author/b',
                                                'private': False, 'visibility': 'public'}}}
        self.metadata = {'url': COMPARE, 'base_commit': {'sha': BASE},
                         'merge_base_commit': {'sha': MERGE}}
        self.texts = {MERGE: 'def route():\n    return 1\n',
                      HEAD: 'def route():\n    return 2\n'}
        self.calls = []
        self.first_error = None

    def fetch(self, url, limit, github_auth):
        self.calls.append((url, limit, github_auth))
        if url in (API, 'https://api.github.com/repos/author/b'):
            return json.dumps({'private': False, 'visibility': 'public',
                               'full_name': url.split('/repos/')[1]})
        if url == API + '/pulls/42':
            return json.dumps(self.pr)
        if url == COMPARE + '?per_page=1&page=1':
            if self.first_error:
                raise self.first_error
            # Exercise the real PublicContext UTF-8 byte bound, not a mocked
            # successful empty comparison or a manually declared budget error.
            return json.dumps({'irrelevant_patch': 'x' * 300_001})
        if url == COMPARE + '?per_page=1&page=2':
            return json.dumps(self.metadata)
        if url.startswith(RAW):
            revision, _, path = url[len(RAW):].partition('/')
            self.assertIn(path, ('src/first.py', 'src/second.py'))
            return self.texts[revision]
        self.fail('Unexpected request: ' + url)

    def read(self, analysis=None):
        with patch.object(scout, 'fetch', self.fetch):
            return pr_revision_sources(self.context, REPO, 42, self.sources,
                                       analysis=analysis)[0]

    def test_byte_limited_compare_acquires_one_pinned_selected_file(self):
        result = self.read({'next_check': 'Read src/second.py, then src/first.py'})
        self.assertEqual(result['displayed_files'], ['src/second.py'])
        self.assertIsNone(result['observed_files'])
        self.assertFalse(result['changed_file_list_available'])
        self.assertFalse(result['patch_exhaustive'])
        self.assertTrue(result['truncated'])
        self.assertIn('-    return 1', result['text'])
        self.assertIn('+    return 2', result['text'])
        self.assertIn('Changed-file list unavailable', result['text'])
        self.assertEqual([x[0] for x in self.calls[-2:]],
                         [RAW + rev + '/src/second.py' for rev in (MERGE, HEAD)])
        self.assertTrue(all(limit <= 1_000_000 for _, limit, _ in self.calls))
        self.assertEqual(self.calls[-3][1], 300_000)
        self.assertTrue(all(limit == 300_000 and auth is False
                            for _, limit, auth in self.calls[-2:]))
        for actual, revision in zip(result['selected_source_identities'], (MERGE, HEAD)):
            self.assertEqual(actual['sha256'], hashlib.sha256(self.texts[revision].encode()).hexdigest())
        self.assertNotIn('/files', ' '.join(url for url, _, _ in self.calls))
        self.assertEqual(len(self.calls), 7)

    def test_external_unshown_or_suffix_request_never_supplies_a_new_target(self):
        for query in ('https://evil.invalid/src/second.py', 'other/src/second.py',
                      'Read src/unseen.py', 'Read second.py', 'Read src/second.py.evil'):
            with self.subTest(query=query):
                self.assertEqual(self.read({'next_check': query})['displayed_files'], ['src/first.py'])
        self.sources = [{'url': 'https://raw.githubusercontent.com/private/repo/' + BASE + '/x.py'}]
        with self.assertRaisesRegex(ValueError, 'no displayed source path'):
            self.read()

    def test_mismatched_metadata_or_unsafe_path_cannot_fetch_source(self):
        original = deepcopy(self.metadata)
        for key, value in (('url', API + '/compare/main...main'),
                           ('base_commit', {'sha': HEAD}),
                           ('merge_base_commit', {'sha': 'main'})):
            self.metadata = deepcopy(original)
            self.metadata[key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.read()
        self.metadata = original
        self.sources[0]['url'] = RAW + BASE + '/src/%2e%2e/private.py'
        with self.assertRaisesRegex(ValueError, 'invalid PR file path'):
            self.read()
        self.assertFalse(any(url.startswith(RAW) for url, _, _ in self.calls))

    def test_other_failures_not_hidden_by_selected_file_fallback(self):
        for error in (ValueError('untrusted source'), OSError('network unavailable')):
            self.calls = []
            self.first_error = error
            with self.subTest(error=error), self.assertRaises(type(error)):
                self.read()
            self.assertTrue(all('page=2' not in url and not url.startswith(RAW)
                                for url, _, _ in self.calls))

    def test_unmodified_path_is_not_a_whole_pr_no_change_verdict(self):
        self.texts[HEAD] = self.texts[MERGE]
        result = self.read()
        self.assertIn('other paths unexamined', result['text'])
        self.assertFalse(result['patch_exhaustive'])

    def test_truncation_unicode_binary_and_no_final_newline(self):
        self.texts[HEAD] = 'x' * 20_000 + '\n'
        result = self.read()
        self.assertIn('patch excerpt truncated', result['text'])
        self.assertLess(len(result['text']), 2600)
        self.texts[HEAD] = '界' * 100_001
        with self.assertRaisesRegex(ValueError, 'read budget'):
            self.read()
        self.texts[HEAD] = 'binary\0file'
        with self.assertRaisesRegex(ValueError, 'binary'):
            self.read()
        self.texts[MERGE], self.texts[HEAD] = 'old', 'new'
        result = self.read()
        self.assertIn('-old\n\\ No newline at end of file\n+new\n', result['text'])

    def test_private_head_rejected_before_budget_or_source_reads(self):
        self.pr['head']['repo']['private'] = True
        with self.assertRaisesRegex(ValueError, 'non-public'):
            self.read()
        self.assertFalse(any('/compare/' in url or url.startswith(RAW)
                             for url, _, _ in self.calls))


if __name__ == '__main__':
    unittest.main()
