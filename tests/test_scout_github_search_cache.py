"""Real loopback HTTP through Scout fetch/normalization; no GitHub or secrets.

The test opener changes transport authority only. Production URL validation,
Request creation, JSON handling, HTTPError headers and cache paths still run.
This is not a hosted Postman simulation, TLS or real GitHub quota validation.
"""

from collections import deque
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from kimi_scout_context import PublicContext
from scout_github_search_cache import SearchCache, SearchDeferred, _rate_wait
import kimi_scout

REPO = 'owner/project'


class Clock:
    def __init__(self):
        self.value = 0

    def monotonic(self):
        return self.value

    def wall(self):
        return 1700000000+self.value

    def advance(self, value):
        self.value += value


class SearchHTTPTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.events = []
        self.scenarios = deque()
        self.private = False
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                owner.events.append(self.path)
                if self.path == '/repos/'+REPO:
                    status, headers, body = 200, {}, {
                        'private':owner.private, 'visibility':'private' if owner.private else 'public',
                        'full_name':REPO}
                elif self.path.startswith('/search/issues?'):
                    status, headers, body = (owner.scenarios.popleft() if owner.scenarios
                                             else (200, {}, {'items':[owner.hit()]}))
                else:
                    status, headers, body = 501, {}, {'message':'unmodeled fixture endpoint'}
                raw = body.encode() if isinstance(body,str) else json.dumps(body).encode()
                self.send_response(status)
                for name,value in headers.items():
                    self.send_header(name,value)
                self.send_header('Content-Length',str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(('127.0.0.1',0),Handler)
        self.thread = threading.Thread(target=self.server.serve_forever,daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)
        direct = urllib.request.build_opener(kimi_scout.NoRedirect(),urllib.request.ProxyHandler({}))
        authority = 'http://127.0.0.1:'+str(self.server.server_port)

        class LoopbackTransport:
            def open(self, request, *, timeout):
                parsed = urllib.parse.urlsplit(request.full_url)
                if parsed.scheme != 'https' or parsed.netloc != 'api.github.com':
                    raise AssertionError('fixture must not reach another endpoint')
                if request.has_header('Authorization'):
                    raise AssertionError('fixture must not load credentials')
                path = parsed.path+('?' + parsed.query if parsed.query else '')
                local = urllib.request.Request(authority+path,headers=dict(request.header_items()))
                return direct.open(local,timeout=timeout)

        self.opener_patch = patch.object(urllib.request,'build_opener',return_value=LoopbackTransport())
        self.opener_patch.start()
        self.addCleanup(self.opener_patch.stop)
        self.clock = Clock()
        self.context = PublicContext(self.temp.name,related_work_cache=True)
        self.cache = SearchCache(clock=self.clock.monotonic,wall=self.clock.wall)
        self.context.related_search_cache = self.cache

    def close_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def searches(self):
        return [x for x in self.events if x.startswith('/search/issues?')]

    def hit(self):
        return {'number':17, 'title':'Existing original repair','body':'Public body',
                'state':'closed','repository_url':'https://api.github.com/repos/'+REPO,
                'html_url':'https://github.com/'+REPO+'/pull/17',
                'pull_request':{'url':'https://api.github.com/repos/'+REPO+'/pulls/17'}}

    def test_positive_cache_preserves_observation_and_caller_mutation_isolated(self):
        first = self.context.duplicate_sources(REPO,'scale_encoding')
        stamp = first[0]['lifecycle_observed_at']
        first[0]['text'] = 'caller trimmed this packet'
        second = self.context.duplicate_sources(REPO,'scale_encoding')
        self.assertEqual(len(self.searches()),1)
        self.assertIn('Public body',second[0]['text'])
        self.assertEqual(second[0]['lifecycle_observed_at'],stamp)
        self.assertEqual(second[0]['observed_report_state'],'closed')
        self.assertFalse(second[0]['search_exhaustive'])
        self.assertFalse(list((Path(self.temp.name)/'public-cache').iterdir()))

    def test_partial_lookup_resumes_cached_first_query_then_real_fallback(self):
        self.scenarios.extend([(200,{}, {'items':[]}), (200,{}, {'items':[self.hit()]})])
        with self.assertRaises(SearchDeferred) as wait:
            self.context.duplicate_sources(REPO,'scale_encoding preparation')
        self.assertEqual(wait.exception.reason,'search_pacing')
        self.assertEqual(len(self.searches()),1)
        self.clock.advance(3.2)
        result = self.context.duplicate_sources(REPO,'scale_encoding preparation')
        self.assertEqual(len(result),1)
        self.assertEqual(len(self.searches()),2)
        self.assertEqual(self.cache.observation()['cache_hits'],1)
        self.context.duplicate_sources(REPO,'scale_encoding preparation')
        self.assertEqual(len(self.searches()),2)

    def test_empty_result_expires_instead_of_becoming_a_permanent_verdict(self):
        self.scenarios.append((200,{}, {'items':[]}))
        self.assertEqual(self.context.duplicate_sources(REPO,'quantizer'),[])
        self.assertEqual(self.context.duplicate_sources(REPO,'quantizer'),[])
        self.assertEqual(len(self.searches()),1)
        self.clock.advance(301)
        self.assertEqual(len(self.context.duplicate_sources(REPO,'quantizer')),1)
        self.assertEqual(len(self.searches()),2)

    def test_primary403_waits_for_reset_without_caching_error_or_retrying(self):
        self.scenarios.append((403,{'X-RateLimit-Remaining':'0',
            'X-RateLimit-Reset':str(int(self.clock.wall()+75))}, {'message':'API rate limit exceeded'}))
        with self.assertRaises(SearchDeferred) as wait:
            self.context.duplicate_sources(REPO,'quantizer')
        self.assertEqual(wait.exception.status,403)
        self.assertEqual(wait.exception.retry_at,self.clock.wall()+75)
        self.assertEqual(self.cache.observation()['cache_entries'],0)
        self.clock.advance(20)
        with self.assertRaises(SearchDeferred):
            self.context.duplicate_sources(REPO,'quantizer')
        self.assertEqual(len(self.searches()),1)
        self.clock.advance(55)
        self.assertEqual(len(self.context.duplicate_sources(REPO,'quantizer')),1)
        self.assertEqual(len(self.searches()),2)

    def test_429_retry_after_and_cached_read_during_cooldown(self):
        self.context.duplicate_sources(REPO,'known_helper')
        self.clock.advance(3.2)
        self.scenarios.append((429,{'Retry-After':'7'}, {'message':'Too Many Requests'}))
        with self.assertRaises(SearchDeferred):
            self.context.duplicate_sources(REPO,'other_helper')
        self.assertEqual(len(self.context.duplicate_sources(REPO,'known_helper')),1)
        self.assertEqual(len(self.searches()),2)
        self.clock.advance(7)
        self.assertEqual(len(self.context.duplicate_sources(REPO,'other_helper')),1)
        self.assertEqual(len(self.searches()),3)

    def test_unclassified403_preserves_original_http_error_and_body(self):
        self.scenarios.append((403,{}, {'message':'Resource not accessible by integration'}))
        with self.assertRaises(urllib.error.HTTPError) as failure:
            self.context.duplicate_sources(REPO,'quantizer')
        self.assertEqual(failure.exception.code,403)
        self.assertIn('not accessible',failure.exception.read().decode())
        self.assertEqual(self.cache.observation()['cache_entries'],0)
        self.assertEqual(self.cache.observation()['cooldown_seconds'],0)

    def test_malformed_json_and_500_are_not_empty_search_results(self):
        self.scenarios.append((200,{},'{invalid json'))
        with self.assertRaises(ValueError):
            self.context.duplicate_sources(REPO,'quantizer')
        self.assertEqual(self.cache.observation()['cache_entries'],0)
        self.clock.advance(3.2)
        self.scenarios.append((500,{},'upstream error'))
        with self.assertRaises(urllib.error.HTTPError):
            self.context.duplicate_sources(REPO,'quantizer')
        self.assertEqual(self.cache.observation()['cache_entries'],0)
        self.assertEqual(len(self.searches()),2)

    def test_cached_material_cannot_override_a_fresh_private_visibility_rejection(self):
        self.context.duplicate_sources(REPO,'quantizer')
        self.context._public_until[REPO] = 0
        self.private = True
        with self.assertRaisesRegex(ValueError,'non-public'):
            self.context.duplicate_sources(REPO,'quantizer')
        self.assertEqual(len(self.searches()),1)

    def test_pr_only_mode_has_distinct_query_and_cache_identity(self):
        self.context.duplicate_sources(REPO,'quantizer')
        self.clock.advance(3.2)
        self.context.duplicate_sources(REPO,'quantizer',pull_requests_only=True)
        queries = [urllib.parse.parse_qs(urllib.parse.urlsplit(x).query)['q'][0]
                   for x in self.searches()]
        self.assertEqual(len(queries),2)
        self.assertNotIn('is:pr',queries[0])
        self.assertIn('is:pr',queries[1])


class CacheBoundsTests(unittest.TestCase):
    def test_lru_limit_and_payload_bound(self):
        clock = Clock()
        cache = SearchCache(limit=2,interval=0,clock=clock.monotonic,wall=clock.wall)
        for key in ['one','two','three']:
            cache.get(key,lambda:[])
        self.assertEqual(list(cache.entries),['two','three'])
        for value in [[{}]*6, [{'text':'x'*65537}]]:
            with self.assertRaises(ValueError):
                cache.get('oversized',lambda:value)
        self.assertEqual(cache.observation()['cache_entries'],2)
        self.assertNotIn('oversized',cache.inflight)

    def test_same_key_inflight_does_not_issue_second_request(self):
        started, release = threading.Event(), threading.Event()
        cache = SearchCache(interval=0)
        outcomes = []

        def fetch():
            started.set()
            if not release.wait(2):
                raise AssertionError('fixture synchronization timeout')
            return []

        child = threading.Thread(target=lambda:outcomes.append(cache.get('same',fetch)))
        child.start()
        self.assertTrue(started.wait(1))
        try:
            with self.assertRaises(SearchDeferred) as wait:
                cache.get('same',lambda:self.fail('duplicate HTTP callback'))
            self.assertEqual(wait.exception.reason,'search_inflight')
        finally:
            release.set()
            child.join(timeout=2)
        self.assertFalse(child.is_alive())
        self.assertEqual(outcomes,[[]])
        self.assertEqual(cache.observation()['requests'],1)

    def test_rate_header_date_malformed_values_and_combined_waits(self):
        def error(code,headers):
            return urllib.error.HTTPError('https://api.github.com/search/issues',code,
                'fixture',headers,io.BytesIO(b'body retained'))
        self.assertEqual(_rate_wait(error(429,{'Retry-After':formatdate(120,usegmt=True)}),100),20)
        self.assertEqual(_rate_wait(error(429,{'Retry-After':'invalid'}),100),60)
        self.assertEqual(_rate_wait(error(403,{'X-RateLimit-Remaining':'0',
            'X-RateLimit-Reset':'175','Retry-After':'10'}),100),75)
        ordinary = error(403,{})
        self.assertIsNone(_rate_wait(ordinary,100))
        self.assertEqual(ordinary.read(),b'body retained')


if __name__ == '__main__':
    unittest.main()
