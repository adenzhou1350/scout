"""Grounded behavior search can find repairs older than a report, within one GET."""
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import kimi_scout_context as context
import kimi_scout_research as research
from scout_cited_issue import issue_behavior_terms

from tests.test_kimi_scout_research import Context
from tests.test_scout_issue_pr_context import API, REPO, pr

TERMS = ('first_flag', 'second_flag')
REPORT = {'url': f'https://github.com/{REPO}/issues/42',
          'text': 'The `first_flag` and `second_flag` arguments are ignored.'}
ANALYSIS = {'hypothesis': 'first_flag is ignored', 'next_check': 'Check second_flag'}


class BehaviorTermsTests(unittest.TestCase):
    def test_only_report_quoted_currently_discussed_identifiers_are_selected(self):
        self.assertEqual(issue_behavior_terms(REPO, 42, [REPORT], ANALYSIS), TERMS)
        report = {**REPORT, 'text': '`unrelated_arg` `first_flag` `second_flag` `third_flag`'}
        self.assertEqual(issue_behavior_terms(REPO, 42, [report],
                         {'hypothesis': 'third_flag second_flag first_flag'}), TERMS)

    def test_foreign_comment_mutable_and_ambiguous_sources_cannot_supply_terms(self):
        for url in [REPORT['url']+'#issuecomment-1', REPORT['url']+'?secret=x',
                    REPORT['url'].replace(REPO, 'other/project'),
                    REPORT['url'].replace('issues', 'pull'), REPORT['url']+'0']:
            with self.subTest(url=url):
                self.assertEqual(issue_behavior_terms(REPO, 42, [{**REPORT, 'url': url}], ANALYSIS), ())
        self.assertEqual(issue_behavior_terms(REPO, 42, [REPORT, {**REPORT, 'text': 'different'}], ANALYSIS), ())

    def test_unquoted_invented_partial_and_injected_names_abstain(self):
        for text in ['first_flag second_flag', '`first_flag`',
                     '`first_flag_suffix` `second_flag`', '`repo:secret/data` `second_flag`',
                     '`first_flag OR is:open` `second_flag`']:
            with self.subTest(text=text):
                self.assertEqual(issue_behavior_terms(REPO, 42, [{**REPORT, 'text': text}], ANALYSIS), ())
        self.assertEqual(issue_behavior_terms(REPO, 42, [REPORT], {'hypothesis': 'first_flag second_flag_suffix'}), ())
        self.assertEqual(issue_behavior_terms(REPO, True, [REPORT], ANALYSIS), ())

    def test_wrapper_replaces_one_number_query_but_keeps_timeline_priority(self):
        producer = object.__new__(research.ResearchProducer)
        producer.context = Mock(spec=['issue_pr_context', 'issue_linked_pr_context'])
        producer.context.issue_pr_context.return_value = {'sources': [], 'status': 'PARTIAL_SEARCH'}
        producer.context.issue_linked_pr_context.return_value = {'sources': []}
        producer.issue_pr_context(REPO, 42, sources=[REPORT], analysis=ANALYSIS)
        producer.context.issue_pr_context.assert_called_once_with(REPO, 42, behavior_terms=TERMS)
        producer.issue_pr_context(REPO, 42, sources=[REPORT], analysis=ANALYSIS, prefer_timeline=True)
        producer.context.issue_linked_pr_context.assert_called_once_with(REPO, 42)
        self.assertEqual(producer.context.issue_pr_context.call_count, 1)

    def test_optional_error_does_not_buy_another_search_or_claim_successful_empty(self):
        producer = object.__new__(research.ResearchProducer)
        producer.context = Mock(spec=['issue_pr_context'])
        producer.context.issue_pr_context.side_effect = OSError('private upstream text')
        result = producer.issue_pr_context(REPO, 42, sources=[REPORT], analysis=ANALYSIS)
        self.assertEqual(result['status'], 'ERROR')
        self.assertEqual(result['error'], 'OSError')
        self.assertNotIn('private', json.dumps(result))
        producer.context.issue_pr_context.assert_called_once_with(REPO, 42, behavior_terms=TERMS)

    def test_real_followup_delivers_older_repair_without_changing_focus_or_depth(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            research.scout.initialize(root)
            spec = {'repo': 'a/b', 'source_prefixes': ['src/'], 'question': 'Check flags'}
            config = root/'research.json'
            config.write_text(json.dumps({'objective': 'Evidence', 'queue_target': 4, 'repos': [spec]}))
            ctx = Context()
            producer = research.ResearchProducer(root, config, context=ctx)
            report = {**REPORT, 'url': 'https://github.com/a/b/issues/42'}
            primary = ctx.source('a/b', 'a'*40, 'src/kernel.py')
            producer.emit('flags-root', spec, [report, primary], 'issue_triage', focus_issue=42)
            analysis = {**ANALYSIS, 'title': 'Ignored flags',
                        'evidence': [{'url': report['url'], 'quote': report['text']}]}
            with research.scout.connect(root) as db:
                parent = db.execute('SELECT id FROM jobs').fetchone()[0]
                db.execute("UPDATE jobs SET state='REVIEW',result=?,finished=? WHERE id=?",
                           (json.dumps({'analysis': analysis}), time.time(), parent))
            older = {'url': 'https://github.com/a/b/pull/9',
                     'text': 'Earlier repair of first_flag and second_flag, before issue42.',
                     'is_pr': True, 'search_exhaustive': False}
            related = {'sources': [older], 'status': 'PARTIAL_SEARCH',
                       'behavior_terms': list(TERMS), 'verified_reference_count': 0}
            with (patch.object(ctx, 'issue_sources', return_value=[report]) as issue,
                  patch.object(ctx, 'issue_pr_context', create=True, return_value=related) as search,
                  patch.object(ctx, 'duplicate_sources') as extra):
                self.assertTrue(producer.followup(spec, {}))
            issue.assert_called_once_with('a/b', 42)
            search.assert_called_once_with('a/b', 42, behavior_terms=TERMS)
            extra.assert_not_called()
            with research.scout.connect(root) as db:
                child = json.loads(db.execute('SELECT packet FROM jobs WHERE id!=?', (parent,)).fetchone()[0])
            self.assertIn(older, child['sources'])
            self.assertEqual(child['focus_issue'], 42)
            self.assertEqual(child['research']['root_job_id'], parent)
            self.assertEqual(child['research']['depth'], 1)
            self.assertEqual(child['issue_pr_lookup']['verified_reference_count'], 0)
            self.assertEqual(child['issue_pr_lookup']['behavior_terms'], list(TERMS))


class BehaviorSearchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.context = context.PublicContext(Path(temp.name), github_auth=True)
        self.calls = []
        self.found = {'items': [pr(body='Handle first_flag and second_flag')],
                      'total_count': 1, 'incomplete_results': False}
        fetch = patch.object(context.scout, 'fetch', side_effect=self.fetch)
        fetch.start()
        self.addCleanup(fetch.stop)

    def fetch(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if url == API:
            return json.dumps({'private': False, 'visibility': 'public', 'full_name': REPO})
        return json.dumps(self.found)

    def test_older_repair_has_literal_evidence_without_invented_issue_reference(self):
        result = self.context.issue_pr_context(REPO, 42, behavior_terms=TERMS)
        self.assertEqual(result['related_candidate_count'], 1)
        self.assertEqual(result['verified_reference_count'], 0)
        source = result['sources'][0]
        self.assertEqual(source['matched_behavior_terms'], list(TERMS))
        self.assertNotIn('referenced_issue', source)
        self.assertNotIn('reference_literal', source)
        query = parse_qs(urlsplit(self.calls[-1][0]).query)
        self.assertEqual(query, {'q': [f'repo:{REPO} is:pr in:title,body "first_flag" "second_flag"'], 'per_page': ['5']})
        self.assertEqual(self.calls[-1][1]['limit'], 300_000)
        self.assertTrue(self.calls[-1][1]['github_auth'])
        self.assertEqual(self.context.issue_pr_context(REPO, 42, behavior_terms=TERMS), result)
        self.assertEqual(len(self.calls), 2)  # visibility plus one cached search
        self.assertFalse(result['search_exhaustive'])

    def test_foreign_mismatched_and_nonliteral_search_hits_are_not_evidence(self):
        items = [pr(n, 'first_flag second_flag') for n in range(1, 6)]
        items[0]['repository_url'] = 'https://api.github.com/repos/other/project'
        items[1]['html_url'] = 'https://github.com/other/project/pull/2'
        items[2]['pull_request']['url'] = API+'/pulls/99'
        items[3]['body'] = 'first_flag second_flag_suffix'
        items[4].pop('pull_request')
        self.found.update(items=items, total_count=20, incomplete_results=True)
        result = self.context.issue_pr_context(REPO, 42, behavior_terms=TERMS)
        self.assertEqual(result['sources'], [])
        self.assertEqual(result['returned_items'], 5)
        self.assertTrue(result['incomplete_results'])
        self.assertEqual(result['related_candidate_count'], 0)

    def test_actual_reference_is_still_separate_and_closed_does_not_mean_merged(self):
        self.found['items'][0].update(body='first_flag second_flag Fixes #42', state='closed')
        result = self.context.issue_pr_context(REPO, 42, behavior_terms=TERMS)
        self.assertEqual(result['verified_reference_count'], 1)
        self.assertEqual(result['sources'][0]['reference_literal'], '#42')
        self.assertEqual(result['sources'][0]['observed_pr_state'], 'closed')
        self.assertNotIn('merged', result['sources'][0])

    def test_term_query_cache_is_separate_from_number_and_other_terms(self):
        self.found['items'][0]['body'] = 'Fixes #42 first_flag second_flag third_flag'
        self.context.issue_pr_context(REPO, 42)
        self.context.issue_pr_context(REPO, 42, behavior_terms=TERMS)
        self.context.issue_pr_context(REPO, 42, behavior_terms=('first_flag', 'third_flag'))
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(len({url for url, _ in self.calls}), 4)

    def test_invalid_terms_never_fetch_or_escape_scope(self):
        for terms in [True, 'first_flag', ['first_flag'], ['first_flag']*2,
                      ['first_flag', 'second_flag', 'third_flag'],
                      ['first_flag', 'repo:other/data'], ['first_flag', ['second_flag']],
                      ['first_flag', 'x'*65], ['first_flag', 'simple']]:
            with self.subTest(terms=terms), self.assertRaises(ValueError):
                self.context.issue_pr_context(REPO, 42, behavior_terms=terms)
        self.assertEqual(self.calls, [])


if __name__ == '__main__':
    unittest.main()
