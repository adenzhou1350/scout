"""Actual curated-card lookup; not decoder/model tests or measured saved cost."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'scripts'))
from scout_lesson_context import lesson_suggestions  # noqa: E402


class AudioSchemaOwnerAdviceTests(unittest.TestCase):
    def test_audio_route_preserves_author_and_native_boundaries(self):
        url = ('https://raw.githubusercontent.com/vllm-project/vllm/'
               '2f8e0de8f6f0fa86d88a56d79ea135422c8d1431/'
               'vllm/multimodal/media/audio.py')
        result = lesson_suggestions('load_audio_pyav mono=False resampling', source_urls=[url])
        card = result['matches'][0]
        self.assertEqual(card['id'], 'audio-resampling-is-not-channel-selection')
        self.assertTrue(result['source_path_match'])
        self.assertEqual(result['oversized_matches_omitted'], 0)
        self.assertIn('already-closed unmerged', card['lesson'])
        self.assertIn('not six independent defects', card['avoid_when'])
        self.assertIn('not an OS/network sandbox', card['avoid_when'])
        self.assertNotIn('qualified', result)

    def test_guidance_counterpart_is_not_new_native_qualification(self):
        url = ('https://raw.githubusercontent.com/vllm-project/vllm/'
               '13058ef4d1fd7c6827de5ad70a669c6811c06ae9/'
               'vllm/v1/structured_output/backend_guidance.py')
        result = lesson_suggestions('Guidance patternProperties literal', source_urls=[url])
        card = result['matches'][0]
        self.assertEqual(card['id'], 'schema-values-are-not-all-subschemas')
        self.assertTrue(result['source_path_match'])
        self.assertEqual(result['oversized_matches_omitted'], 0)
        self.assertTrue(any(r['url'].endswith('/pull/58746') for r in card['evidence']))
        self.assertTrue(any('not a new native test' in r['note'] for r in card['evidence']))
        self.assertNotIn('qualified', result)


if __name__ == '__main__':
    unittest.main()
