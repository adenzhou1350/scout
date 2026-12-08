"""Real curated-card retrieval, not native memory or model-efficacy tests."""
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from scout_lesson_context import MAX_CARD_BYTES,lesson_suggestions  # noqa: E402


class RetentionAdviceTests(unittest.TestCase):
    def test_notification_advice_retains_allocator_and_qualification_boundaries(self):
        url=('https://raw.githubusercontent.com/vllm-project/vllm/'
             '876d5da8316a81180b8c7f10dea5ffab5b5a849f/'
             'vllm/distributed/device_communicators/shm_broadcast.py')
        result=lesson_suggestions('SpinCondition CONFLATE mailbox RSS',source_urls=[url])
        card=result['matches'][0]
        self.assertEqual(card['id'],'zmq-conflate-is-not-total-memory-bound')
        self.assertTrue(result['source_path_match'])
        self.assertEqual(result['oversized_matches_omitted'],0)
        self.assertLessEqual(len(json.dumps(card).encode()),MAX_CARD_BYTES)
        self.assertIn('resident pages',card['lesson'])
        self.assertIn('not a shared universal memory diagnosis',card['avoid_when'])
        self.assertIn('not a scored NO_LEAD',card['avoid_when'])
        self.assertIn('one-second PR19140',card['avoid_when'])
        self.assertNotIn('qualified',result)

    def test_existing_iterator_capacity_is_findable_from_selected_test_metadata(self):
        url=('https://raw.githubusercontent.com/more-itertools/more-itertools/'
             '4aeb4338ae1407d8da9723e86da99efeb446f719/tests/test_more.py')
        result=lesson_suggestions('more-itertools thread PID native',source_urls=[url])
        card=result['matches'][0]
        self.assertEqual(card['id'],'task-pid-quota-is-not-user-nproc')
        self.assertTrue(result['source_path_match'])
        self.assertIn('100-thread cohort',card['lesson'])
        self.assertIn('64-task limit',card['lesson'])
        self.assertIn('not memory',card['avoid_when'])
        self.assertNotIn('qualified',result)


if __name__=='__main__':
    unittest.main()
