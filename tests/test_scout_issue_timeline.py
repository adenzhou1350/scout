"""Offline linked-work retrieval boundaries; no model, network or code execution."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import kimi_scout_context as ctx
from scout_issue_timeline import linked_pr_context

REPO = "owner/project"
API = f"https://api.github.com/repos/{REPO}"
TIMELINE = f"{API}/issues/42/timeline?per_page=50&page=1"


def event(number=7):
    return {"event": "cross-referenced", "source": {"type": "issue", "issue": {
        "number": number, "title": "Different title", "body": "No issue number in body",
        "state": "open", "url": f"{API}/issues/{number}", "repository_url": API,
        "html_url": f"https://github.com/{REPO}/pull/{number}",
        "pull_request": {"url": f"{API}/pulls/{number}"},
    }}}


def issue_event(number=8):
    value = event(number)
    item = value["source"]["issue"]
    item.pop("pull_request")
    item["html_url"] = f"https://github.com/{REPO}/issues/{number}"
    item["body"] = "Related roadmap report, not a pull request or approval"
    return value


def comment_event(number=51, body="I can contribute the tested fix. Please assign it to me."):
    return {"event": "commented", "id": number, "body": body,
            "url": f"{API}/issues/comments/{number}",
            "html_url": f"https://github.com/{REPO}/issues/42#issuecomment-{number}"}


class TimelineTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.context = ctx.PublicContext(Path(temp.name), github_auth=True)
        self.events = [event()]
        self.calls = []
        self.private = False
        mocked = patch.object(ctx.scout, "fetch", side_effect=self.fetch)
        mocked.start()
        self.addCleanup(mocked.stop)

    def fetch(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if url == API:
            return json.dumps({"private": self.private, "visibility": "public", "full_name": REPO})
        if url == f"{API}/issues/42":
            return json.dumps({"number": 42, "title": "Report", "body": "bug", "comments": 0})
        self.assertEqual(url, TIMELINE)
        self.assertEqual(kwargs["limit"], 300_000)
        self.assertTrue(kwargs["github_auth"])
        if isinstance(self.events, Exception):
            raise self.events
        return json.dumps(self.events)

    def lookup(self):
        return linked_pr_context(self.context, REPO, 42)

    def clear_cache(self):
        self.context._cache_path("issue-linked-pr", [REPO, 42]).unlink(missing_ok=True)

    def test_author_login_survives_cold_and_warm_compact_evidence(self):
        pr = event()
        pr['source']['issue']['user'] = {'login': 'peer-author', 'email': 'omit@example.com'}
        comment = comment_event(body='I can work on this; quoting adenzhou1350 is not authorship.')
        comment['user'] = {'login': 'another-contributor', 'followers_url': 'https://evil/'}
        self.events = [pr, comment]
        first = self.lookup()
        self.assertEqual([s.get('observed_author_login') for s in first['sources']],
                         ['peer-author', 'another-contributor'])
        self.assertEqual(self.lookup(), first)
        raw = self.context._cache_path('issue-linked-pr', [REPO, 42]).read_text()
        self.assertNotIn('omit@example.com', raw)
        self.assertNotIn('followers_url', raw)
        self.assertEqual(sum(url == TIMELINE for url, _ in self.calls), 1)

    def test_closed_prs_retain_distinct_merge_observations_on_cold_and_warm_reads(self):
        self.events = [event(7), event(8), event(9)]
        for entry in self.events:
            entry['source']['issue']['state'] = 'closed'
        self.events[0]['source']['issue']['pull_request']['merged_at'] = '2026-03-17T20:48:43Z'
        self.events[1]['source']['issue']['pull_request']['merged_at'] = None
        first = self.lookup()
        self.assertEqual(first['sources'][0]['observed_pr_merged_at'], '2026-03-17T20:48:43Z')
        self.assertIsNone(first['sources'][1]['observed_pr_merged_at'])
        self.assertNotIn('observed_pr_merged_at', first['sources'][2])
        self.assertEqual(self.lookup(), first)
        self.assertEqual([url for url, _ in self.calls], [API, TIMELINE])
        cached = self.context._load(self.context._cache_path('issue-linked-pr', [REPO, 42]))
        links = [e['source']['issue']['pull_request'] for e in cached['events']]
        self.assertEqual(links[0]['merged_at'], '2026-03-17T20:48:43Z')
        self.assertIsNone(links[1]['merged_at'])
        self.assertNotIn('merged_at', links[2])

    def test_malformed_merge_time_and_related_issue_do_not_become_unmerged_prs(self):
        for value in (True, 0, {}, '', '2026-02-30T20:48:43Z',
                      '2026-3-17T20:48:43Z', '2026-03-17T20:48:43+00:00'):
            with self.subTest(value=value):
                self.clear_cache()
                pr, issue = event(), issue_event()
                pr['source']['issue']['pull_request']['merged_at'] = value
                issue['source']['issue']['merged_at'] = '2026-03-17T20:48:43Z'
                self.events = [pr, issue]
                first = self.lookup()
                self.assertEqual(len(first['sources']), 2)
                self.assertTrue(all('observed_pr_merged_at' not in s for s in first['sources']))
                self.assertEqual(self.lookup(), first)

    def test_existing_fresh_cache_keeps_unknown_merge_state_without_extra_get(self):
        cached_event = event()
        cached_event['source']['issue']['state'] = 'closed'
        cache = self.context._cache_path('issue-linked-pr', [REPO, 42])
        ctx.scout.write_json(cache, dict(version=5, at=1000,
            events=[cached_event], events_observed=1))
        current = event()
        current['source']['issue']['state'] = 'closed'
        current['source']['issue']['pull_request']['merged_at'] = '2026-03-17T20:48:43Z'
        self.events = [current]
        with patch('scout_issue_timeline.time.time', return_value=1001):
            self.assertNotIn('observed_pr_merged_at', self.lookup()['sources'][0])
        self.assertEqual(sum(url == TIMELINE for url, _ in self.calls), 0)
        with patch('scout_issue_timeline.time.time', return_value=1901):
            self.assertEqual(self.lookup()['sources'][0]['observed_pr_merged_at'],
                             '2026-03-17T20:48:43Z')
            self.assertEqual(self.lookup()['sources'][0]['observed_pr_merged_at'],
                             '2026-03-17T20:48:43Z')
        self.assertEqual(sum(url == TIMELINE for url, _ in self.calls), 1)

    def test_v4_cache_refreshes_once_instead_of_guessing_missing_author(self):
        cache = self.context._cache_path('issue-linked-pr', [REPO, 42])
        ctx.scout.write_json(cache, dict(version=4, at=1000,
            events=[comment_event()], events_observed=1))
        current = comment_event()
        current['user'] = {'login': 'actual-author'}
        self.events = [current]
        with patch('scout_issue_timeline.time.time', return_value=1001):
            first = self.lookup()
            self.assertEqual(first['sources'][0].get('observed_author_login'), 'actual-author')
            self.assertEqual(self.lookup(), first)
        self.assertEqual(sum(url == TIMELINE for url, _ in self.calls), 1)

    def test_issue_integration_recovers_pr_without_body_reference(self):
        sources = self.context.issue_sources(REPO, 42)
        self.assertEqual(len(sources), 2)
        self.assertEqual(sources[1]["url"], f"https://github.com/{REPO}/pull/7")
        self.assertEqual(sources[1]["relationship"], "issue_timeline_cross_reference")
        self.assertEqual(sources[1]["referenced_issue"], 42)
        self.assertFalse(sources[0]["linked_pr_lookup"]["search_exhaustive"])
        self.assertFalse(sources[0]["comments_truncated"])
        self.assertEqual([url for url, _ in self.calls], [API, f"{API}/issues/42", TIMELINE])

    def test_initial_lookup_and_followup_share_one_bounded_timeline_get(self):
        initial = self.context.issue_linked_pr_context(REPO, 42)
        sources = self.context.issue_sources(REPO, 42)
        self.assertEqual(initial["sources"], sources[1:])
        self.assertEqual(sum(url == TIMELINE for url, _ in self.calls), 1)
        self.assertEqual(sum(url == f"{API}/issues/42" for url, _ in self.calls), 1)

    def test_deduplicated_first_three_prs_and_bounded_text(self):
        self.events = [event(), event(), event(8), event(9), event(10)]
        self.events[0]["source"]["issue"]["body"] = "x" * 10000
        result = self.lookup()
        self.assertEqual(len(result["sources"]), 3)
        self.assertEqual(result["events_observed"], 5)
        self.assertTrue(result["sources"][0]["truncated"])
        self.assertTrue(all(len(s["text"]) <= 1800 for s in result["sources"]))
        cache = self.context._cache_path("issue-linked-pr", [REPO, 42])
        self.assertLess(cache.stat().st_size, 12_000)
        self.assertEqual(self.lookup(), result)

    def test_related_issue_preserved_without_becoming_pr_or_extra_fetch(self):
        self.events = [issue_event(), event()]
        sources = self.context.issue_sources(REPO, 42)
        self.assertEqual([s['url'] for s in sources], [
            f'https://github.com/{REPO}/issues/42',
            f'https://github.com/{REPO}/pull/7',
            f'https://github.com/{REPO}/issues/8',
        ])
        related = sources[-1]
        self.assertFalse(related['is_pr'])
        self.assertEqual(related['observed_issue_state'], 'open')
        self.assertNotIn('observed_pr_state', related)
        self.assertIn('Related issues are not PRs', related['relationship_scope'])
        self.assertEqual([url for url, _ in self.calls], [API, f'{API}/issues/42', TIMELINE])
        # Warm initial/followup reads preserve both kinds and use the same GET.
        self.assertEqual(self.lookup()['sources'], sources[1:])
        self.assertEqual(sum(url == TIMELINE for url, _ in self.calls), 1)

    def test_related_issues_share_cap_and_never_displace_three_prs(self):
        self.events = [issue_event(n) for n in range(20, 25)] + [event(n) for n in (7, 8, 9)]
        self.assertEqual([s['url'] for s in self.lookup()['sources']], [
            f'https://github.com/{REPO}/pull/{n}' for n in (7, 8, 9)
        ])
        self.clear_cache()
        self.events = [issue_event(20), issue_event(20), issue_event(21), event(7)]
        self.assertEqual([s['url'] for s in self.lookup()['sources']], [
            f'https://github.com/{REPO}/pull/7',
            f'https://github.com/{REPO}/issues/20',
            f'https://github.com/{REPO}/issues/21',
        ])

    def test_related_issue_identity_rejects_self_foreign_and_forged_links(self):
        forged = issue_event(9)
        forged['source']['issue']['repository_url'] = API + '-private'
        wrong_path = issue_event(10)
        wrong_path['source']['issue']['html_url'] = f'https://github.com/{REPO}/pull/10'
        malformed = issue_event(11)
        malformed['source']['issue']['pull_request'] = None
        self.events = [issue_event(42), forged, wrong_path, malformed]
        self.assertEqual(self.lookup()['sources'], [])
        self.assertTrue(all(url in (API, TIMELINE) for url, _ in self.calls))

    def test_embedded_comments_fill_unused_slots_without_extra_get_or_verdict(self):
        self.events = [comment_event(), {"event": "labeled"}, comment_event(52)]
        result = self.lookup()
        sources = result['sources']
        self.assertEqual([s['url'] for s in sources], [
            f'https://github.com/{REPO}/issues/42#issuecomment-{n}' for n in (52, 51)
        ])
        self.assertTrue(all(s['relationship'] == 'issue_timeline_comment' for s in sources))
        self.assertTrue(all(not s['is_pr'] and not s['search_exhaustive'] for s in sources))
        self.assertTrue(all('Please assign it to me.' in s['text'] for s in sources))
        self.assertTrue(all('ownership verdict' not in s for s in sources))
        self.assertEqual(self.lookup(), result)
        self.assertEqual([url for url, _ in self.calls], [API, TIMELINE])

    def test_comments_share_existing_cap_and_reserve_one_observed_comment(self):
        self.events = [comment_event(n) for n in range(50, 55)] + [event(), issue_event()]
        result = self.lookup()
        self.assertEqual(len(result['sources']), 3)
        self.assertEqual(result['sources'][-1]['url'], f'https://github.com/{REPO}/issues/42#issuecomment-54')
        self.clear_cache()
        self.events += [event(9)]
        self.assertEqual([s['relationship'] for s in self.lookup()['sources']],
                         ['issue_timeline_cross_reference'] * 2 + ['issue_timeline_comment'])

    def test_full_reference_budget_retains_latest_valid_comment_cold_and_warm(self):
        rejected = comment_event(52, 'This behavior is not a supported API; do not restore it.')
        forged = comment_event(53, 'This should not replace the real comment.')
        forged['html_url'] = 'https://github.com/other/project/issues/42#issuecomment-53'
        self.events = [comment_event(51), issue_event(20)] + [event(n) for n in (7, 8, 9)] + [rejected, forged]
        result = self.lookup()
        self.assertEqual([s['url'] for s in result['sources']], [
            f'https://github.com/{REPO}/pull/7',
            f'https://github.com/{REPO}/pull/8',
            rejected['html_url'],
        ])
        self.assertIn('do not restore it.', result['sources'][-1]['text'])
        self.assertFalse(result['search_exhaustive'])
        self.assertEqual(result['events_observed'], len(self.events))
        self.assertTrue(all(len(s['text']) <= 1800 for s in result['sources']))
        self.assertEqual(self.lookup(), result)
        self.assertEqual([url for url, _ in self.calls], [API, TIMELINE])

    def test_invalid_comments_do_not_reserve_a_source_slot(self):
        invalid = comment_event()
        invalid['url'] = f'{API}/issues/comments/999'
        self.events = [event(n) for n in (7, 8, 9)] + [invalid]
        result = self.lookup()
        self.assertEqual([s['url'] for s in result['sources']], [
            f'https://github.com/{REPO}/pull/{n}' for n in (7, 8, 9)
        ])
        self.assertEqual(self.lookup(), result)
        self.assertEqual([url for url, _ in self.calls], [API, TIMELINE])

    def test_v3_reference_only_cache_cannot_hide_observed_comment(self):
        cache = self.context._cache_path('issue-linked-pr', [REPO, 42])
        ctx.scout.write_json(cache, dict(version=3, at=1000,
            events=[event(n) for n in (7, 8, 9)], events_observed=4))
        self.events = [event(n) for n in (7, 8, 9)] + [comment_event(52, 'Please stop this restoration.')]
        with patch('scout_issue_timeline.time.time', return_value=1001):
            result = self.lookup()
            self.assertEqual(self.lookup(), result)
        self.assertEqual(result['sources'][-1]['relationship'], 'issue_timeline_comment')
        self.assertIn('Please stop this restoration.', result['sources'][-1]['text'])
        self.assertEqual(sum(url == TIMELINE for url, _ in self.calls), 1)

    def test_comment_tail_and_partial_flag_survive_compact_cache(self):
        body = 'Reproduction start\n' + 'x' * 10000 + '\nI can submit a PR with the tests.'
        self.events = [comment_event(51, body), comment_event(51, body), comment_event(52, 'unrelated')]
        first = self.lookup()
        self.assertEqual(len(first['sources']), 2)
        source = first['sources'][-1]
        self.assertTrue(source['text'].endswith('I can submit a PR with the tests.'))
        self.assertTrue(source['truncated'])
        self.assertLessEqual(len(source['text']), 1800)
        self.assertEqual(self.lookup(), first)
        self.assertLess(self.context._cache_path('issue-linked-pr', [REPO, 42]).stat().st_size, 12000)

    def test_invalid_comment_identity_or_body_is_not_followed_or_retained(self):
        mutations = [
            lambda x: x.update(id=True), lambda x: x.update(id=-1),
            lambda x: x.update(id=10**18 + 1), lambda x: x.update(body={}),
            lambda x: x.update(body='   '), lambda x: x.update(event='referenced'),
            lambda x: x.update(html_url=f'https://github.com/{REPO}/issues/43#issuecomment-51'),
            lambda x: x.update(html_url='https://github.com/private/repo/issues/42#issuecomment-51'),
            lambda x: x.update(url=f'{API}/issues/comments/52'),
        ]
        for mutate in mutations:
            with self.subTest(mutate=mutate):
                self.clear_cache()
                item = comment_event()
                mutate(item)
                self.events = [item]
                self.assertEqual(self.lookup()['sources'], [])
        self.assertTrue(all(url in (API, TIMELINE) for url, _ in self.calls))

    def test_full_issue_read_does_not_duplicate_comments_from_existing_endpoint(self):
        self.events = [comment_event()]
        original = self.context._json
        def response(url, *args, **kwargs):
            if url == f'{API}/issues/42':
                return dict(number=42, title='Report', body='bug', comments=1)
            if url == f'{API}/issues/42/comments?per_page=3&page=1':
                return [dict(id=51, body='Actual last-page comment')]
            return original(url, *args, **kwargs)
        with patch.object(self.context, '_json', side_effect=response):
            sources = self.context.issue_sources(REPO, 42)
        self.assertEqual(len(sources), 2)
        self.assertEqual(sources[-1]['text'], 'Actual last-page comment')
        self.assertEqual(len({source['url'] for source in sources}), len(sources))

    def test_v2_cache_without_comments_refreshes_once(self):
        cache = self.context._cache_path('issue-linked-pr', [REPO, 42])
        ctx.scout.write_json(cache, dict(version=2, at=1000, events=[], events_observed=2))
        self.events = [comment_event()]
        with patch('scout_issue_timeline.time.time', return_value=1001):
            first = self.lookup()
            self.assertEqual(self.lookup(), first)
        self.assertEqual(len(first['sources']), 1)
        self.assertEqual(sum(url == TIMELINE for url, _ in self.calls), 1)

    def test_legacy_pr_only_cache_is_refreshed_once_with_explicit_version(self):
        cache = self.context._cache_path('issue-linked-pr', [REPO, 42])
        ctx.scout.write_json(cache, {'at': 1000, 'events': [event()], 'events_observed': 1})
        self.events = [issue_event()]
        with patch('scout_issue_timeline.time.time', return_value=1001):
            first = self.lookup()
            second = self.lookup()
        self.assertEqual(first, second)
        self.assertFalse(first['sources'][0]['is_pr'])
        self.assertEqual(sum(url == TIMELINE for url, _ in self.calls), 1)

    def test_bad_source_event_and_foreign_or_forged_links_are_not_followed(self):
        mutations = [
            lambda x: x.update(event="referenced"),
            lambda x: x.update(source="bad"),
            lambda x: x["source"].update(type="commit"),
            lambda x: x["source"].update(issue=[]),
            lambda x: x["source"]["issue"].update(number=True),
            lambda x: x["source"]["issue"].update(number=-1),
            lambda x: x["source"]["issue"].update(repository_url=API + "-other"),
            lambda x: x["source"]["issue"].update(url=f"{API}/issues/700"),
            lambda x: x["source"]["issue"].update(html_url="https://github.com/private/repo/pull/7"),
            lambda x: x["source"]["issue"]["pull_request"].update(url="https://evil/pulls/7"),
            lambda x: x["source"]["issue"].pop("pull_request"),
            lambda x: x["source"]["issue"].update(state="merged"),
            lambda x: x["source"]["issue"].update(body={}),
        ]
        for change in mutations:
            with self.subTest(change=change):
                self.clear_cache()
                item = event()
                change(item)
                self.events = [item]
                self.assertEqual(self.lookup()["sources"], [])
        self.assertTrue(all(url in (API, TIMELINE) for url, _ in self.calls))

    def test_empty_null_body_and_closed_pr_are_only_partial_observations(self):
        self.events = []
        self.assertEqual(self.lookup()["status"], "PARTIAL_TIMELINE")
        self.clear_cache()
        self.events = [event()]
        self.events[0]["source"]["issue"].update(body=None, state="closed")
        source = self.lookup()["sources"][0]
        self.assertEqual(source["observed_pr_state"], "closed")
        self.assertIn("Not a coverage, fix, merge", source["relationship_scope"])
        self.assertFalse(source["search_exhaustive"])

    def test_ttl_future_and_invalid_cache_refetch(self):
        with patch("scout_issue_timeline.time.time", return_value=1000):
            self.lookup()
            self.lookup()
        self.assertEqual(sum(url == TIMELINE for url, _ in self.calls), 1)
        with patch("scout_issue_timeline.time.time", return_value=999):
            self.lookup()
        with patch("scout_issue_timeline.time.time", return_value=1900):
            self.lookup()
        self.assertEqual(sum(url == TIMELINE for url, _ in self.calls), 3)
        ctx.scout.write_json(self.context._cache_path("issue-linked-pr", [REPO, 42]),
                             {"at": 1900, "events": {}})
        with patch("scout_issue_timeline.time.time", return_value=1901):
            self.lookup()
        self.assertEqual(sum(url == TIMELINE for url, _ in self.calls), 4)

    def test_unavailable_or_malformed_is_not_empty_success(self):
        for value in [OSError("unavailable"), {}, [event()] * 51, [{"padding": "x" * 300000}]]:
            with self.subTest(value=type(value)):
                self.clear_cache()
                self.events = value
                result = self.lookup()
                self.assertEqual(result["status"], "TIMELINE_UNAVAILABLE")
                self.assertFalse(result["search_exhaustive"])
                self.assertEqual(result["sources"], [])

    def test_private_and_invalid_issue_rejected_before_timeline(self):
        self.private = True
        with self.assertRaisesRegex(ValueError, "non-public"):
            self.lookup()
        self.assertEqual(len(self.calls), 1)
        self.calls.clear()
        for number in [True, 0, -1, "42 is:pr", 1_000_000_001]:
            with self.assertRaises(ValueError):
                linked_pr_context(self.context, REPO, number)
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
