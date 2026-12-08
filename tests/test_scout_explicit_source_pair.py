"""Do not replace two requested fixed-tree production files with a test."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import kimi_scout_research as research


class ExplicitSourcePairTests(unittest.TestCase):
    source = 'src/engine.py'
    scheduler = 'src/scheduler.py'
    companion = 'tests/test_engine.py'

    def choose(self, request, *, files=None, hypothesis='', evidence=''):
        snapshot = dict(commit='a' * 40, files=files or [self.source, self.scheduler, self.companion])
        packet = dict(repo='a/b', sources=[dict(
            url='https://raw.githubusercontent.com/a/b/' + snapshot['commit'] + '/' + self.source,
            text='1: class Engine: pass\n' + evidence,
        )])
        return research.followup_test_request(packet, snapshot, dict(next_check=request, hypothesis=hypothesis))

    def test_two_full_production_paths_keep_source_slots(self):
        self.assertIsNone(self.choose('Read src/engine.py and src/scheduler.py'))

    def test_two_unique_basenames_keep_source_slots(self):
        self.assertIsNone(self.choose('请补充 engine.py 与 scheduler.py 的完整失败调用链'))

    def test_one_source_retains_companion(self):
        self.assertEqual(self.choose('Read engine.py')['path'], self.companion)

    def test_no_source_request_retains_companion(self):
        self.assertEqual(self.choose('Investigate release timing')['path'], self.companion)

    def test_fewer_than_two_file_mentions_do_not_scan_the_tree(self):
        class NoScan:
            def __iter__(self):
                raise AssertionError('Unnecessary whole-tree scan')

        for request in ('Investigate release timing', 'Read engine.py'):
            self.assertFalse(research._requested_production_pair(dict(repo='a/b'), dict(files=NoScan()), request))

    def test_hypothesis_alone_does_not_override_next_choice(self):
        self.assertEqual(self.choose('Read engine.py', hypothesis='src/engine.py and src/scheduler.py')['path'], self.companion)

    def test_unknown_second_file_retains_companion(self):
        self.assertEqual(self.choose('engine.py and missing.py')['path'], self.companion)

    def test_explicit_test_is_not_removed(self):
        self.assertEqual(self.choose('engine.py and tests/test_engine.py')['path'], self.companion)

    def test_three_named_files_do_not_choose_a_pair(self):
        files = [self.source, self.scheduler, self.companion, 'src/third.py']
        self.assertEqual(self.choose('engine.py scheduler.py third.py', files=files)['path'], self.companion)

    def test_ambiguous_basename_retains_companion(self):
        files = [self.source, self.scheduler, self.companion, 'legacy/scheduler.py']
        self.assertEqual(self.choose('engine.py and scheduler.py', files=files)['path'], self.companion)

    def test_single_ambiguous_name_is_not_a_pair(self):
        files = [self.source, self.scheduler, self.companion, 'legacy/scheduler.py']
        self.assertEqual(self.choose('scheduler.py', files=files)['path'], self.companion)

    def test_two_full_paths_with_same_basename_are_explicit(self):
        files = [self.source, self.scheduler, self.companion, 'legacy/scheduler.py']
        self.assertIsNone(self.choose('src/scheduler.py and legacy/scheduler.py', files=files))

    def test_foreign_or_traversal_paths_do_not_supply_choices(self):
        for request in ('foreign/engine.py and foreign/scheduler.py', '../src/engine.py ../src/scheduler.py',
                        'https://example.com/src/engine.py https://example.com/src/scheduler.py'):
            with self.subTest(request=request):
                self.assertEqual(self.choose(request)['path'], self.companion)

    def test_mixed_native_language_names_do_not_require_python(self):
        files = [self.source, self.companion, 'src/engine.cpp', 'src/scheduler.rs']
        self.assertIsNone(self.choose('src/engine.cpp and src/scheduler.rs', files=files))

    def test_non_source_text_does_not_supply_a_production_choice(self):
        files = [self.source, self.companion, 'docs/contract.md']
        self.assertEqual(self.choose('engine.py and docs/contract.md', files=files)['path'], self.companion)

    def test_unique_pinned_same_repo_citation_resolves_basename(self):
        files = [self.source, self.scheduler, self.companion, 'legacy/scheduler.py']
        link = 'https://github.com/a/b/blob/' + 'b' * 40 + '/src/scheduler.py#L10-L20'
        self.assertIsNone(self.choose('engine.py and scheduler.py', files=files, evidence=link))

    def test_citation_is_not_a_fetch_or_revision_authority(self):
        files = [self.source, self.scheduler, self.companion, 'legacy/scheduler.py']
        for link in (
            'https://github.com/other/b/blob/' + 'b' * 40 + '/src/scheduler.py',
            'https://github.com/a/b/blob/main/src/scheduler.py',
            'https://github.com/a/b/blob/' + 'b' * 40 + '/src/missing.py',
            'https://github.com/a/b/blob/' + 'b' * 40 + '/src/scheduler.py.extra',
            'src/scheduler.py',
        ):
            with self.subTest(link=link):
                self.assertEqual(self.choose('engine.py and scheduler.py', files=files, evidence=link)['path'], self.companion)

    def test_two_cited_candidates_remain_ambiguous(self):
        files = [self.source, self.scheduler, self.companion, 'legacy/scheduler.py']
        links = ' '.join('https://github.com/a/b/blob/' + 'b' * 40 + '/' + path
                         for path in (self.scheduler, 'legacy/scheduler.py'))
        self.assertEqual(self.choose('engine.py and scheduler.py', files=files, evidence=links)['path'], self.companion)

    def test_single_cited_ambiguous_name_does_not_invent_second_choice(self):
        files = [self.source, self.scheduler, self.companion, 'legacy/scheduler.py']
        link = 'https://github.com/a/b/blob/' + 'b' * 40 + '/src/scheduler.py'
        self.assertEqual(self.choose('scheduler.py', files=files, evidence=link)['path'], self.companion)


if __name__ == '__main__':
    unittest.main()
