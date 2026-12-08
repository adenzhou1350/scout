"""Changed-file metadata must not imply changed code or suppress a source view."""
import copy
import hashlib
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from scout_audit_context import contextual_audit_change
from scout_source_order import changed_envelope_windows


REPO, BASE, HEAD, PATH = 'owner/project', 'a' * 40, 'b' * 40, 'src/worker.py'


def blob(text):
    raw = text.encode()
    return hashlib.sha1(b'blob ' + str(len(raw)).encode() + b'\0' + raw).hexdigest()


class AuditChangeTests(unittest.TestCase):
    def prepare(self, before='old\nkeep\nend\n', after='new\nkeep\nend\n', start=2, end=3, path=PATH):
        class Cache:
            def __init__(self):
                self.calls = []
                self.texts = {BASE: before, HEAD: after}

            def cached_source_text(self, repo, commit, requested_path):
                self.calls.append((repo, commit, requested_path))
                return self.texts.get(commit)

            def source(self, *args, **kwargs):
                raise AssertionError('must not acquire source')

            def _read(self, *args, **kwargs):
                raise AssertionError('must not fetch')

        self.cache = Cache()
        self.snapshot = {'commit': HEAD, 'files': [path], 'blobs': {path: blob(after)}}
        self.plan = {**changed_envelope_windows(before, after, 3), 'base_source_commit': BASE, 'base_blob': blob(before)}
        lines = after.splitlines()
        self.source = {'url': f'https://raw.githubusercontent.com/{REPO}/{HEAD}/{path}', 'start_line': start,
                       'end_line': end, 'total_lines': len(lines),
                       'text': '\n'.join(f'{i+1}: {lines[i]}' for i in range(start-1, end)), 'truncated': True}
        self.path = path

    def annotate(self):
        return contextual_audit_change(self.cache, REPO, self.snapshot, self.path, self.source, self.plan)

    def test_unchanged_suffix_keeps_the_same_source_and_discloses_no_skip_rule(self):
        self.prepare()
        original = copy.deepcopy(self.source)
        result = self.annotate()
        info = result.pop('source_change_context')
        self.assertEqual(result, original)
        self.assertEqual(self.source, original)
        self.assertEqual(info['relation'], 'OUTSIDE_CHANGE_ENVELOPE')
        self.assertIn('not a skip rule', info['scope'])
        self.assertLess(len(json.dumps(info).encode()), 1000)
        self.assertEqual(self.cache.calls, [(REPO, BASE, PATH), (REPO, HEAD, PATH)])

    def test_envelope_overlap_does_not_mean_every_line_changed(self):
        self.prepare('a\nkeep\nz\n', 'b\nkeep\ny\n', 2, 2)
        info = self.annotate()['source_change_context']
        self.assertEqual(info['relation'], 'OVERLAPS_CHANGE_ENVELOPE')
        self.assertIn('not an exact changed-line claim', info['scope'])

    def test_literal_interior_matches_base_without_hiding_the_window(self):
        self.prepare('old\nkeep\nline\nz\n', 'new\nkeep\nline\ny\n', 2, 3)
        original = copy.deepcopy(self.source)
        result = self.annotate()
        info = result.pop('source_change_context')
        self.assertEqual(result, original)
        self.assertEqual(info['relation'], 'OVERLAPS_CHANGE_ENVELOPE')
        self.assertEqual(info.get('base_window'), {
            'status': 'UNIQUE_LITERAL_MATCH', 'start_line': 2, 'end_line': 3,
        })
        self.assertIn('not a skip rule', info['scope'])
        self.assertEqual(self.cache.calls, [(REPO, BASE, PATH), (REPO, HEAD, PATH)])

    def test_literal_base_location_can_differ_after_insertion(self):
        self.prepare('head\nkeep\nline\nold\n',
                     'new\nmore\nhead\nkeep\nline\nchanged\n', 3, 5)
        info = self.annotate()['source_change_context']
        self.assertEqual(info.get('base_window'), {
            'status': 'UNIQUE_LITERAL_MATCH', 'start_line': 1, 'end_line': 3,
        })
        self.assertEqual((info['window_start_line'], info['window_end_line']), (3, 5))

    def test_overlapping_duplicate_line_sequences_do_not_invent_an_origin(self):
        self.prepare('a\na\na\nold\n', 'a\na\nchanged\n', 1, 2)
        self.assertEqual(self.annotate()['source_change_context'].get('base_window'), {
            'status': 'AMBIGUOUS_LITERAL_MATCH',
        })

    def test_substring_within_a_line_is_not_a_complete_line_match(self):
        self.prepare('prefix_keep\nold\n', 'keep\nnew\n', 1, 1)
        self.assertEqual(self.annotate()['source_change_context'].get('base_window'), {
            'status': 'NO_LITERAL_MATCH',
        })

    def test_literal_match_normalizes_existing_logical_line_endings(self):
        self.prepare('old\r\nkeep\r\nend\r\n', 'new\nkeep\nend\n', 2, 3)
        self.assertEqual(self.annotate()['source_change_context'].get('base_window'), {
            'status': 'UNIQUE_LITERAL_MATCH', 'start_line': 2, 'end_line': 3,
        })

    def test_deletion_preserves_boundary_and_never_invents_deleted_current_lines(self):
        self.prepare('a\nremoved\nb\n', 'a\nb\n', 2, 2)
        info = self.annotate()['source_change_context']
        self.assertEqual((info['changed_new_start'], info['changed_new_end']), (2, 1))
        self.assertEqual(info['relation'], 'DELETION_BOUNDARY_IN_WINDOW')
        self.source.update(start_line=1, end_line=1, text='1: a')
        self.assertEqual(self.annotate()['source_change_context']['relation'], 'OUTSIDE_DELETION_BOUNDARY')

    def test_go_and_crlf_views_are_line_provenance_not_language_execution(self):
        self.prepare('old\r\nkeep\r\nend\r\n', 'new\r\nkeep\r\nend\r\n', path='src/worker.go')
        self.assertEqual(self.annotate()['source_change_context']['relation'], 'OUTSIDE_CHANGE_ENVELOPE')
        self.prepare('a\nkeep\nend\n', 'a\r\nkeep\r\nend\r\n')
        self.assertIs(self.annotate(), self.source)  # No logical change envelope.

    def test_plan_forgery_hash_or_blob_substitution_cannot_label_a_window(self):
        for change in ({'base_blob': '0' * 40}, {'before_sha256': '0' * 64}, {'after_sha256': '0' * 64},
                       {'changed_new_start': 2}, {'deletion_boundary': 0}, {'policy': 'unreviewed'}):
            with self.subTest(change=change):
                self.prepare()
                self.plan.update(change)
                self.assertIs(self.annotate(), self.source)
        self.prepare()
        self.snapshot['blobs'][PATH] = '0' * 40
        self.assertIs(self.annotate(), self.source)

    def test_missing_oversize_or_changed_cache_is_not_reacquired(self):
        for raw in (None, 'substituted', 'x' * (512 * 1024 + 1), 'nul\0', '\ud800'):
            with self.subTest(raw_kind=type(raw).__name__, size=len(raw or '')):
                self.prepare()
                self.cache.texts[BASE] = raw
                self.assertIs(self.annotate(), self.source)

    def test_wrong_pin_bounds_and_clipped_text_retain_unknown_context(self):
        for change in ({'url': f'https://raw.githubusercontent.com/{REPO}/main/{PATH}'},
                       {'start_line': True}, {'end_line': 99}, {'total_lines': 99}, {'text': '2: kee'}):
            with self.subTest(change=change):
                self.prepare()
                self.source.update(change)
                self.assertIs(self.annotate(), self.source)
        self.prepare()
        self.assertIs(contextual_audit_change(self.cache, REPO, self.snapshot, PATH, self.source, None), self.source)

    def test_cached_code_is_never_executed(self):
        self.prepare("raise RuntimeError('old')\nkeep\nend\n", "raise RuntimeError('new')\nkeep\nend\n")
        self.assertIn('source_change_context', self.annotate())


if __name__ == '__main__':
    unittest.main()
