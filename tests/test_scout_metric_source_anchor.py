"""An existing lesson's real source anchor survives unrelated lexical pressure."""
import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import knowledge_notes
from scout_lesson_context import lesson_suggestions, MAX_CARD_BYTES

URL = ('https://github.com/eyuansu62/agent-retrieval-bench/blob/'
       '07014c986f3deadb1548c62b32c0ffbe6a81465d/'
       'src/agent_retrieval_bench/repomap_eval.py')
RAW = URL.replace('github.com/', 'raw.githubusercontent.com/').replace('/blob/', '/')
QUERY = 'RepoMap hash seed tied Counter graph reference cap'


class MetricSourceAnchorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.metric = json.loads((knowledge_notes.DEFAULT_DIRECTORY /
                                 'validate-evaluation-metric-invariants.json').read_text())
        self.competitor = dict(
            id='unrelated-reference', title=QUERY, applies_when=QUERY,
            lesson=QUERY, avoid_when='Different repository; applicability unproven.',
            status='hypothesis', evidence=[dict(url='https://example.org/unrelated',
                                             note='Unrelated lexical pressure fixture.')],
        )
        self.save(self.metric)
        self.save(self.competitor)

    def save(self, card):
        (self.directory / (card['id'] + '.json')).write_text(json.dumps(card))

    def lookup(self, url=RAW):
        return lesson_suggestions(QUERY, source_urls=[url], directory=self.directory)

    def test_actual_source_anchor_beats_unrelated_high_keyword_overlap(self):
        self.assertTrue(any(e['url'] == URL for e in self.metric['evidence']))
        self.assertLessEqual(len(json.dumps(self.metric, ensure_ascii=False).encode()),
                             MAX_CARD_BYTES)
        result = self.lookup()
        self.assertEqual(result['matches'], [self.metric])
        self.assertTrue(result['source_path_match'])
        self.assertNotIn('qualified', result)

    def test_missing_anchor_control_falls_back_without_inventing_an_association(self):
        without = copy.deepcopy(self.metric)
        without['evidence'] = [e for e in without['evidence'] if e['url'] != URL]
        self.save(without)
        result = self.lookup()
        self.assertEqual(result['matches'], [self.competitor])
        self.assertNotIn('source_path_match', result)

    def test_other_repository_and_revision_keep_existing_affinity_boundaries(self):
        self.assertEqual(self.lookup(RAW.replace('eyuansu62/', 'unrelated/'))['matches'],
                         [self.competitor])
        older_advice = self.lookup(RAW.replace('07014c986f3deadb1548c62b32c0ffbe6a81465d', 'a'*40))
        self.assertEqual(older_advice['matches'], [self.metric])
        self.assertTrue(older_advice['source_path_match'])
        self.assertEqual(older_advice['status'], 'ADVISORY_MATCH')


if __name__ == '__main__':
    unittest.main()
