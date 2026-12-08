"""The narrow native finding remains advisory, bounded and retrievable."""
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import knowledge_notes  # noqa: E402
from scout_lesson_context import MAX_CARD_BYTES, lesson_suggestions  # noqa: E402


class BulkDestinationLessonTests(unittest.TestCase):
    def test_scoped_card_is_valid_and_within_context_budget(self):
        root = Path(__file__).resolve().parents[1]
        card = json.loads((root/'knowledge/lessons/fsspec-bulk-destination-normalization.json').read_text(encoding='utf8'))
        knowledge_notes.validate(card)
        self.assertLessEqual(len(json.dumps(card, ensure_ascii=False).encode()), MAX_CARD_BYTES)
        self.assertIn('unequal-list rejection policy', card['avoid_when'])
        self.assertIn('merge does not make the whole file bug-free', card['avoid_when'])
        self.assertEqual(card['evidence'][0]['url'], 'https://github.com/fsspec/filesystem_spec/pull/2376')

    def test_query_retrieval_does_not_grant_qualification(self):
        result = lesson_suggestions('fsspec AsyncFileSystem paired-list local destinations bare filenames')
        self.assertIn('fsspec-bulk-destination-normalization', [card['id'] for card in result['matches']])
        self.assertNotIn('qualified', result)


if __name__ == '__main__':
    unittest.main()
