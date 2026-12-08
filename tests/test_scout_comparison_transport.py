import contextlib
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from scout_comparison_transport import (
    ComparisonTransport, completion_shape, diagnose_single_request_journal, summarize_journal,
)


def completion(usage=True):
    result = {"id": "synthetic", "object": "chat.completion", "created": 1,
              "model": "fixture-model", "choices": [{"index": 0, "finish_reason": "stop",
              "message": {"role": "assistant", "content": "fixture-final"}}]}
    if usage:
        result["usage"] = {"prompt_tokens": 11, "completion_tokens": 17,
                           "prompt_tokens_details": {"cached_tokens": 5},
                           "completion_tokens_details": {"reasoning_tokens": 7}}
    return json.dumps(result).encode()


@contextlib.contextmanager
def provider_fixture(status=200, payload=None, delay=0, content_type="application/json",
                     capture_headers=()):
    requests = []
    payload = completion() if payload is None else payload

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            headers = ({name: self.headers.get(name) for name in capture_headers}
                       if capture_headers else self.headers.get("Authorization"))
            requests.append((self.path, raw, headers))
            time.sleep(delay)
            try:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            except OSError:
                pass  # Expected when the tested transport enforces its timeout.

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1/chat/completions", requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(2)
        assert not thread.is_alive()


@unittest.skipUnless(importlib.util.find_spec("httpx"), "optional real HTTP dependency unavailable")
class ComparisonHTTPTests(unittest.TestCase):
    def transport(self, root, endpoint, **changes):
        config = root / "provider.json"
        config.write_text(json.dumps(dict(endpoint=endpoint, model="fixture-model",
                                         alias="synthetic", allow_http=True,
                                         api_key="fixture-upstream-key")), encoding="utf-8")
        limits = dict(max_requests=2, reported_token_stop=1000, wall_seconds=20,
                      request_seconds=2, max_output_tokens=300)
        limits.update(changes)
        return ComparisonTransport(config, root / "journal.jsonl", **limits)

    def send(self, relay, *, raw=None, key=None, **changes):
        body = dict(model="fixture-model", messages=[dict(role="user", content="synthetic")],
                    max_tokens=300, n=1)
        body.update(changes)
        raw = json.dumps(body).encode() if raw is None else raw
        request = urllib.request.Request(relay.base_url + "/chat/completions", data=raw,
            headers={"Authorization": "Bearer " + (relay.api_key if key is None else key),
                     "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as error:
            with error:
                return error.code, error.read()

    def events(self, root):
        return [json.loads(line) for line in (root / "journal.jsonl").read_text(encoding="utf-8").splitlines()]

    def test_journal_sync_failure_never_rewrites_a_paid_response_as_unknown(self):
        for persisted in (False, True):
            with self.subTest(persisted=persisted), tempfile.TemporaryDirectory() as directory, \
                    provider_fixture() as (url, received):
                root = Path(directory)
                with self.transport(root, url) as relay:
                    record = relay._record

                    def fail_return(event, **fields):
                        if event != "upstream_returned" or persisted:
                            record(event, **fields)
                        if event == "upstream_returned":
                            raise OSError("simulated journal failure")

                    with patch.object(relay, "_record", side_effect=fail_return):
                        for _ in range(2):
                            status, body = self.send(relay)
                            self.assertEqual(status, 400)
                            self.assertIn(b"journal_write_failed", body)
                            self.assertNotIn(b"fixture-final", body)
                    self.assertEqual(relay.summary()["known_reported_tokens"], 28)
                self.assertEqual(len(received), 1)
                events = [row["event"] for row in self.events(root)]
                self.assertEqual(events, ["opened", "dispatch_reserved"]
                                 + (["upstream_returned"] if persisted else []))
                usage = summarize_journal(root / "journal.jsonl")
                self.assertEqual(usage["known_reported_tokens"], 28 if persisted else 0)
                self.assertEqual(usage["unknown_usage_attempts"], int(not persisted))
                self.assertFalse(usage["journal_closed"])

    def test_failed_reservation_never_dispatches_or_settles_the_journal(self):
        with tempfile.TemporaryDirectory() as directory, provider_fixture() as (url, received):
            root = Path(directory)
            with self.transport(root, url) as relay:
                # fsync runs after the reserved event was written and flushed.
                with patch("scout_comparison_transport.os.fsync", side_effect=OSError):
                    status, body = self.send(relay)
                self.assertEqual(status, 400)
                self.assertIn(b"journal_write_failed", body)
                self.assertEqual(relay.summary()["upstream_attempts"], 0)
            self.assertEqual(received, [])
            self.assertEqual([row["event"] for row in self.events(root)],
                             ["opened", "dispatch_reserved"])
            usage = summarize_journal(root / "journal.jsonl")
            self.assertEqual(usage["pending_attempts"], 1)
            self.assertFalse(usage["journal_closed"])

    def test_success_preserves_body_and_charges_inclusive_usage(self):
        with tempfile.TemporaryDirectory() as directory, provider_fixture() as (url, received):
            root = Path(directory)
            with self.transport(root, url) as relay:
                raw = b'{"model":"fixture-model","messages":[],"max_tokens":300,"n":1,"temperature":0.2}'
                self.assertEqual(self.send(relay, raw=raw), (200, completion()))
                summary = relay.summary()
                key = relay.api_key
            self.assertEqual(received, [("/v1/chat/completions", raw, "Bearer fixture-upstream-key")])
            self.assertEqual(summary["known_reported_tokens"], 28)
            self.assertEqual(summary["upstream_attempts"], 1)
            self.assertEqual(summary["unknown_usage_attempts"], 0)
            events = self.events(root)
            self.assertEqual(events[1]["event"], "dispatch_reserved")
            self.assertEqual(events[2]["event"], "upstream_returned")
            self.assertEqual(events[2]["usage"]["cached_input_tokens"], 5)
            self.assertNotIn(key, json.dumps(events))
            self.assertNotIn("fixture-upstream-key", json.dumps(events))
            self.assertFalse(relay._thread.is_alive())
            self.assertEqual(summarize_journal(root / "journal.jsonl"), dict(
                upstream_attempts=1, known_reported_tokens=28, unknown_usage_attempts=0,
                pending_attempts=0, journal_closed=True, local_requests=1))

    def test_wire_diagnostics_do_not_rewrite_or_publish_response_content(self):
        value = json.loads(completion())
        value['choices'][0].update(finish_reason='length', message={
            'role': 'assistant', 'content': 'VISIBLE_PRIVATE_SENTINEL',
            'reasoning_content': 'REASONING_PRIVATE_SENTINEL',
            'tool_calls': [{'function': {'arguments': 'ARGS_PRIVATE_SENTINEL'}}]})
        raw = json.dumps(value).encode()
        with tempfile.TemporaryDirectory() as directory, provider_fixture(payload=raw) as (url, received):
            root = Path(directory)
            with self.transport(root, url) as relay:
                self.assertEqual(self.send(relay), (200, raw))
            row = next(x for x in self.events(root) if x['event']=='upstream_returned')
            self.assertEqual(row['completion_shape']['choices'][0], {
                'finish_reason': 'length', 'content_kind': 'text',
                'content_characters': 24, 'reasoning_content_characters': 26,
                'tool_call_count': 1})
            self.assertEqual(summarize_journal(root/'journal.jsonl')['known_reported_tokens'], 28)
            for sentinel in ('VISIBLE_PRIVATE_SENTINEL', 'REASONING_PRIVATE_SENTINEL', 'ARGS_PRIVATE_SENTINEL'):
                self.assertNotIn(sentinel, (root/'journal.jsonl').read_text())
            self.assertEqual(len(received), 1)

    def test_request_limit_denies_before_a_second_upstream_dispatch(self):
        with tempfile.TemporaryDirectory() as directory, provider_fixture() as (url, received):
            root = Path(directory)
            with self.transport(root, url, max_requests=1) as relay:
                self.assertEqual(self.send(relay)[0], 200)
                status, raw = self.send(relay)
                self.assertEqual(status, 400)
                self.assertIn(b"comparison_controller_stop", raw)
                self.assertEqual(relay.summary()["stop_reason"], "request_limit")
                self.assertEqual(relay.summary()["local_requests"], 2)
            self.assertEqual(len(received), 1)

    def test_inclusive_post_response_stop_does_not_pretend_a_hard_token_cap(self):
        with tempfile.TemporaryDirectory() as directory, provider_fixture() as (url, received):
            root = Path(directory)
            with self.transport(root, url, reported_token_stop=27) as relay:
                self.assertEqual(self.send(relay)[0], 400)
                self.assertEqual(relay.summary()["known_reported_tokens"], 28)
                self.assertEqual(self.send(relay)[0], 400)
            self.assertEqual(len(received), 1)

    def test_single_paid_response_diagnosis_distinguishes_local_stop_from_success(self):
        for stop, expected_http, expected_class in (
                (27, 400, "LOCAL_POST_USAGE_BUDGET_REJECTION"),
                (28, 200, "UPSTREAM_SUCCESS_NO_LOCAL_DENIAL")):
            with self.subTest(stop=stop), tempfile.TemporaryDirectory() as directory, provider_fixture() as (url, received):
                root = Path(directory)
                with self.transport(root, url, reported_token_stop=stop) as relay:
                    status, body = self.send(relay)
                    self.assertEqual(status, expected_http)
                    if status == 400:
                        self.assertNotIn(b"fixture-final", body)
                journal = root / "journal.jsonl"
                before = journal.read_bytes()
                diagnosis = diagnose_single_request_journal(journal)
                self.assertEqual(diagnosis["classification"], expected_class)
                self.assertEqual(diagnosis["upstream_http_status"], 200)
                self.assertEqual(diagnosis["model_output_validity"], "NOT_ASSESSED")
                self.assertEqual(diagnosis["accounting"]["known_reported_tokens"], 28)
                self.assertEqual(diagnosis["accounting"]["unknown_usage_attempts"], 0)
                self.assertEqual(journal.read_bytes(), before)
                self.assertEqual(len(received), 1)

    def test_provider_http_error_and_unknown_usage_are_not_local_budget_failures(self):
        for status, payload, expected_class in (
                (400, b'{"error":{"message":"synthetic bad request"}}', "UPSTREAM_HTTP_FAILURE"),
                (200, completion(False), "UPSTREAM_SUCCESS_USAGE_UNKNOWN")):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as directory, provider_fixture(status=status, payload=payload) as (url, received):
                root = Path(directory)
                with self.transport(root, url) as relay:
                    self.assertEqual(self.send(relay)[0], 400)
                diagnosis = diagnose_single_request_journal(root / "journal.jsonl")
                self.assertEqual(diagnosis["classification"], expected_class)
                self.assertEqual(diagnosis["upstream_http_status"], status)
                self.assertEqual(diagnosis["model_output_validity"], "NOT_ASSESSED")
                self.assertEqual(diagnosis["accounting"]["unknown_usage_attempts"], 1)
                self.assertEqual(len(received), 1)

    def test_second_local_request_prevents_single_request_attribution(self):
        with tempfile.TemporaryDirectory() as directory, provider_fixture() as (url, received):
            root = Path(directory)
            with self.transport(root, url, reported_token_stop=27) as relay:
                self.assertEqual(self.send(relay)[0], 400)
                self.assertEqual(self.send(relay)[0], 400)
            diagnosis = diagnose_single_request_journal(root / "journal.jsonl")
            self.assertEqual(diagnosis["classification"], "MULTI_REQUEST_JOURNAL_UNATTRIBUTED")
            self.assertEqual(diagnosis["accounting"]["known_reported_tokens"], 28)
            self.assertEqual(len(received), 1)

    def test_missing_usage_is_not_filled_with_free_tokens_or_retried(self):
        with tempfile.TemporaryDirectory() as directory, provider_fixture(payload=completion(False)) as (url, received):
            root = Path(directory)
            with self.transport(root, url) as relay:
                self.assertEqual(self.send(relay)[0], 400)
                self.assertEqual(self.send(relay)[0], 400)
                self.assertEqual(relay.summary()["unknown_usage_attempts"], 1)
                self.assertEqual(relay.summary()["stop_reason"], "usage_unknown")
            returned = next(x for x in self.events(root) if x["event"] == "upstream_returned")
            self.assertIsNone(returned["usage"])
            self.assertEqual(len(received), 1)

    def test_multiple_successes_share_one_token_stop_including_exact_boundary(self):
        for stop, second_status in ((56, 200), (55, 400)):
            with self.subTest(stop=stop), tempfile.TemporaryDirectory() as directory, provider_fixture() as (url, received):
                root = Path(directory)
                with self.transport(root, url, max_requests=4, reported_token_stop=stop) as relay:
                    self.assertEqual(self.send(relay)[0], 200)
                    self.assertEqual(self.send(relay)[0], second_status)
                    self.assertEqual(self.send(relay)[0], 400)
                    self.assertEqual(relay.summary()["known_reported_tokens"], 56)
                    self.assertEqual(relay.summary()["stop_reason"], "reported_token_stop")
                self.assertEqual(len(received), 2)
                self.assertEqual(summarize_journal(root / "journal.jsonl")["known_reported_tokens"], 56)

    def test_service_error_preserved_and_next_sdk_attempt_cannot_reach_provider(self):
        raw = b'{"error":{"message":"synthetic outage"}}'
        with tempfile.TemporaryDirectory() as directory, provider_fixture(status=503, payload=raw) as (url, received):
            root = Path(directory)
            with self.transport(root, url) as relay:
                self.assertEqual(self.send(relay), (503, raw))
                self.assertEqual(self.send(relay)[0], 400)
                self.assertEqual(relay.summary()["upstream_attempts"], 1)
                self.assertEqual(relay.summary()["unknown_usage_attempts"], 1)
            self.assertEqual(len(received), 1)

    def test_whole_request_timeout_keeps_unknown_reservation(self):
        with tempfile.TemporaryDirectory() as directory, provider_fixture(delay=1.5) as (url, received):
            root = Path(directory)
            with self.transport(root, url, request_seconds=1) as relay:
                start = time.monotonic()
                self.assertEqual(self.send(relay)[0], 400)
                self.assertLess(time.monotonic()-start, 2)
                self.assertEqual(self.send(relay)[0], 400)
                self.assertEqual(relay.summary()["stop_reason"], "upstream_outcome_unknown")
                self.assertEqual(relay.summary()["unknown_usage_attempts"], 1)
            self.assertEqual(len(received), 1)
            self.assertTrue(any(x["event"] == "dispatch_reserved" for x in self.events(root)))

    def test_wall_expiry_before_dispatch_does_not_charge_upstream(self):
        with tempfile.TemporaryDirectory() as directory, provider_fixture() as (url, received):
            root = Path(directory)
            with self.transport(root, url, wall_seconds=0.01) as relay:
                time.sleep(0.02)
                self.assertEqual(self.send(relay)[0], 400)
                self.assertEqual(relay.summary()["upstream_attempts"], 0)
                self.assertEqual(relay.summary()["stop_reason"], "wall_limit")
            self.assertEqual(received, [])

    def test_private_loopback_key_and_body_contract_are_enforced(self):
        with tempfile.TemporaryDirectory() as directory, provider_fixture() as (url, received):
            root = Path(directory)
            with self.transport(root, url) as relay:
                self.assertEqual(self.send(relay, key="not-authorized")[0], 401)
                for change in ({"model": "unapproved"}, {"max_tokens": 301},
                               {"max_tokens": True}, {"n": 2}, {"stream": True}):
                    self.assertEqual(self.send(relay, **change)[0], 400)
                self.assertEqual(relay.summary()["upstream_attempts"], 0)
            self.assertEqual(received, [])

    def test_completion_token_limit_is_forwarded_without_rewriting(self):
        with tempfile.TemporaryDirectory() as directory, provider_fixture() as (url, received):
            root = Path(directory)
            raw = (b'{"model":"fixture-model","messages":[{"role":"user","content":"synthetic"}],'
                   b'"max_completion_tokens":300,"tools":[]}')
            with self.transport(root, url) as relay:
                self.assertEqual(self.send(relay, raw=raw)[0], 200)
            self.assertEqual(received, [("/v1/chat/completions", raw, "Bearer fixture-upstream-key")])
            reserved = next(row for row in self.events(root) if row["event"] == "dispatch_reserved")
            self.assertEqual(reserved["max_tokens"], 300)
            self.assertEqual(summarize_journal(root / "journal.jsonl")["known_reported_tokens"], 28)

    def test_two_token_limits_cannot_bypass_the_dispatch_cap(self):
        with tempfile.TemporaryDirectory() as directory, provider_fixture() as (url, received):
            root = Path(directory)
            with self.transport(root, url) as relay:
                for value in (300, 301):
                    with self.subTest(value=value):
                        self.assertEqual(self.send(relay, max_tokens=1, max_completion_tokens=value)[0], 400)
                self.assertEqual(relay.summary()["upstream_attempts"], 0)
            self.assertEqual(received, [])

    def test_completion_token_limit_requires_one_bounded_positive_integer(self):
        with tempfile.TemporaryDirectory() as directory, provider_fixture() as (url, received):
            root = Path(directory)
            with self.transport(root, url) as relay:
                for value in (0, -1, True, 301, None, "300"):
                    body = {"model": "fixture-model", "messages": [], "max_completion_tokens": value}
                    with self.subTest(value=value):
                        self.assertEqual(self.send(relay, raw=json.dumps(body).encode())[0], 400)
                self.assertEqual(relay.summary()["upstream_attempts"], 0)
            self.assertEqual(received, [])

    def test_provider_choice_count_mismatch_is_charged_and_withheld(self):
        for requested, returned in ((1, 2), (2, 1)):
            with self.subTest(requested=requested, returned=returned), \
                    tempfile.TemporaryDirectory() as directory, provider_fixture(payload=json.dumps({
                        **json.loads(completion()),
                        "choices": [json.loads(completion())["choices"][0]] * returned,
                    }).encode()) as (url, received):
                root = Path(directory)
                with self.transport(root, url, max_samples=2) as relay:
                    status, body = self.send(relay, n=requested)
                    self.assertEqual(status, 400)
                    self.assertIn(b"upstream_choice_count_mismatch", body)
                    self.assertEqual(self.send(relay, n=requested)[0], 400)
                    self.assertEqual(relay.summary()["known_reported_tokens"], 28)
                    self.assertEqual(relay.summary()["upstream_attempts"], 1)
                self.assertEqual(len(received), 1)
                observed = next(row for row in self.events(root) if row["event"] == "upstream_returned")
                self.assertEqual(observed["status"], 200)
                self.assertEqual(observed["completion_shape"]["choice_count"], returned)
                self.assertEqual(observed["stop_reason"], "upstream_choice_count_mismatch")
                self.assertEqual(summarize_journal(root / "journal.jsonl")["known_reported_tokens"], 28)

    def test_sdk_mode_forwards_all_choices_unchanged_for_the_original_client(self):
        first = json.loads(completion())["choices"][0]
        empty = {**first, "index": 1, "message": {"role": "assistant", "content": ""}}
        for choices in ([first, empty], [empty, first], [], [first, {**first, "index": 1}]):
            payload = json.dumps({**json.loads(completion()), "choices": choices}).encode()
            with self.subTest(choices=choices), tempfile.TemporaryDirectory() as directory, \
                    provider_fixture(payload=payload) as (url, received):
                root = Path(directory)
                with self.transport(root, url, response_cardinality="sdk", max_requests=1) as relay:
                    status, body = self.send(relay)
                    self.assertEqual((status, body), (200, payload))
                    self.assertEqual(self.send(relay)[0], 400)
                    self.assertEqual(relay.summary()["known_reported_tokens"], 28)
                self.assertEqual(len(received), 1)
                events = self.events(root)
                self.assertEqual(events[0]["response_cardinality"], "sdk")
                reserved = next(e for e in events if e["event"] == "dispatch_reserved")
                self.assertTrue(reserved["samples_explicit"])
                self.assertEqual(reserved["output_limit_field"], "max_tokens")
                returned = next(e for e in events if e["event"] == "upstream_returned")
                self.assertEqual(returned["completion_shape"]["choice_count"], len(choices))
                self.assertIsNone(returned["stop_reason"])
                self.assertEqual(summarize_journal(root / "journal.jsonl")["known_reported_tokens"], 28)

    def test_sdk_mode_does_not_waive_accounting_or_reported_budget_stops(self):
        for usage, stop, reason in ((False, 1000, "usage_unknown"),
                                    (True, 20, "reported_token_stop")):
            response = json.loads(completion(usage=usage))
            response["choices"] *= 2
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as directory, \
                    provider_fixture(payload=json.dumps(response).encode()) as (url, received):
                root = Path(directory)
                with self.transport(root, url, response_cardinality="sdk", reported_token_stop=stop) as relay:
                    status, body = self.send(relay)
                    self.assertEqual(status, 400)
                    self.assertIn(reason.encode(), body)
                    self.assertEqual(self.send(relay)[0], 400)
                self.assertEqual(len(received), 1)

    def test_sdk_response_handling_is_explicit_and_single_sample_chat_only(self):
        for changes in ({"response_cardinality": "auto"},
                        {"response_cardinality": True},
                        {"response_cardinality": "sdk", "request_contract": "messages"},
                        {"response_cardinality": "sdk", "request_contract": "token-completions"},
                        {"response_cardinality": "sdk", "max_samples": 2}):
            with self.subTest(changes=changes), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                with self.assertRaises(ValueError):
                    self.transport(root, "http://127.0.0.1:1/v1/chat/completions", **changes)
                self.assertFalse((root / "journal.jsonl").exists())

    def test_existing_journal_is_never_resumed_or_overwritten(self):
        with tempfile.TemporaryDirectory() as directory, provider_fixture() as (url, _):
            root = Path(directory)
            with self.transport(root, url):
                before = (root / "journal.jsonl").read_bytes()
                with self.assertRaises(FileExistsError):
                    self.transport(root, url)
                self.assertEqual((root / "journal.jsonl").read_bytes(), before)

    def test_configured_effort_is_not_silently_ignored_or_injected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "provider.json"
            for field, value in (("reasoning_effort", "low"), ("thinking_mode", "disabled"),
                                 ("api_format", "responses"), ("api_format", "chat_completions")):
                config.write_text(json.dumps(dict(endpoint="http://127.0.0.1:1/v1/chat/completions",
                    model="fixture-model", alias="synthetic", allow_http=True, **{field: value})), encoding="utf-8")
                with self.subTest(field=field), self.assertRaisesRegex(ValueError, field):
                    ComparisonTransport(config, root / "journal.jsonl", max_requests=1,
                        reported_token_stop=100, wall_seconds=1, request_seconds=1, max_output_tokens=300)
                self.assertFalse((root / "journal.jsonl").exists())

    def test_simultaneous_calls_cannot_both_claim_the_final_request(self):
        with tempfile.TemporaryDirectory() as directory, provider_fixture(delay=0.1) as (url, received):
            root = Path(directory)
            with self.transport(root, url, max_requests=1) as relay:
                with ThreadPoolExecutor(max_workers=2) as pool:
                    replies = list(pool.map(lambda _: self.send(relay)[0], range(2)))
                self.assertEqual(sorted(replies), [200, 400])
                self.assertEqual(relay.summary()["upstream_attempts"], 1)
            self.assertEqual(len(received), 1)

    def test_html_proxy_error_preserves_real_status_without_retry(self):
        raw = b"<html>synthetic proxy outage</html>"
        with tempfile.TemporaryDirectory() as directory, provider_fixture(
                status=502, payload=raw, content_type="text/html") as (url, received):
            root = Path(directory)
            with self.transport(root, url) as relay:
                self.assertEqual(self.send(relay), (502, raw))
                self.assertEqual(self.send(relay)[0], 400)
                self.assertEqual(relay.summary()["unknown_usage_attempts"], 1)
            self.assertEqual(len(received), 1)

    def test_invalid_json_success_is_unknown_not_a_free_valid_response(self):
        with tempfile.TemporaryDirectory() as directory, provider_fixture(payload=b"not-json") as (url, received):
            root = Path(directory)
            with self.transport(root, url) as relay:
                self.assertEqual(self.send(relay)[0], 400)
                self.assertEqual(relay.summary()["unknown_usage_attempts"], 1)
                self.assertEqual(relay.summary()["upstream_attempts"], 1)
            self.assertEqual(len(received), 1)


@unittest.skipUnless(importlib.util.find_spec("httpx"), "optional real HTTP dependency unavailable")
class MessagesHTTPTests(unittest.TestCase):
    def response(self):
        return {"id": "fixture-message", "type": "message", "role": "assistant",
                "model": "fixture-model", "stop_reason": "tool_use",
                "content": [{"type": "text", "text": "PRIVATE_MESSAGE_TEXT"},
                            {"type": "tool_use", "id": "fixture-tool", "name": "bash",
                             "input": {"command": "PRIVATE_TOOL_ARGUMENT"}}],
                "usage": {"input_tokens": 322, "output_tokens": 44,
                          "cache_creation_input_tokens": 0, "cache_read_input_tokens": 159}}

    def transport(self, root, url, **changes):
        config = root / "provider.json"
        config.write_text(json.dumps(dict(endpoint=url.replace(
            "/v1/chat/completions", "/anthropic/v1/messages"), model="fixture-model",
            alias="native-messages-fixture", allow_http=True, api_key="fixture-upstream-key")),
            encoding="utf8")
        options = dict(max_requests=2, reported_token_stop=1000, wall_seconds=20,
                       request_seconds=2, max_output_tokens=1024, request_contract="messages")
        options.update(changes)
        return ComparisonTransport(config, root / "journal.jsonl", **options)

    def send(self, relay, *, path="/v1/messages", key=None, version="2023-06-01",
             extra_headers=None, raw=None, **changes):
        body = dict(model="fixture-model", messages=[dict(role="user", content="fixture")],
                    max_tokens=1024, stream=False)
        body.update(changes)
        raw = json.dumps(body).encode() if raw is None else raw
        headers = {"x-api-key": relay.api_key if key is None else key,
                   "Content-Type": "application/json"}
        if version is not None:
            headers["anthropic-version"] = version
        headers.update(extra_headers or {})
        request = urllib.request.Request(relay.base_url[:-3] + path, data=raw, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as error:
            with error:
                return error.code, error.read()

    def test_native_bytes_tools_and_version_pass_without_credentials_or_text_in_journal(self):
        payload = json.dumps(self.response()).encode()
        captured = ("x-api-key", "Authorization", "anthropic-version")
        with tempfile.TemporaryDirectory() as directory, provider_fixture(
                payload=payload, capture_headers=captured) as (url, received):
            root = Path(directory)
            with self.transport(root, url) as relay:
                raw = (b'{"model":"fixture-model","messages":[{"role":"user","content":"fixture"}],'
                       b'"max_tokens":1024,"stream":false,"tools":[{"name":"bash",'
                       b'"input_schema":{"type":"object"}}],"tool_choice":{"type":"auto"}}')
                status, body = self.send(relay, raw=raw, extra_headers={"Authorization": "Bearer discarded-caller-key"})
                self.assertEqual((status, body), (200, payload))
                local_key = relay.api_key
            self.assertEqual(received, [("/anthropic/v1/messages", raw,
                {"x-api-key": "fixture-upstream-key", "Authorization": None,
                 "anthropic-version": "2023-06-01"})])
            rows = [json.loads(line) for line in (root / "journal.jsonl").read_text().splitlines()]
            self.assertEqual(rows[0]["request_contract"], "messages")
            returned = next(row for row in rows if row["event"] == "upstream_returned")
            self.assertEqual(returned["usage"], dict(input_tokens=481, output_tokens=44,
                total_tokens=525, uncached_input_tokens=322, cached_input_tokens=159,
                cache_creation_input_tokens=0, accounting="messages_disjoint_cache"))
            self.assertEqual(returned["completion_shape"], dict(stop_reason="tool_use",
                block_count=2, tool_call_count=1, text_characters=20, complete=True))
            self.assertEqual(summarize_journal(root / "journal.jsonl")["known_reported_tokens"], 525)
            for secret in (local_key, "fixture-upstream-key", "discarded-caller-key",
                           "PRIVATE_MESSAGE_TEXT", "PRIVATE_TOOL_ARGUMENT"):
                self.assertNotIn(secret, (root / "journal.jsonl").read_text())
            self.assertFalse(relay._thread.is_alive())

    def test_vendor_sdk_path_and_absent_version_stay_explicit(self):
        captured = ("x-api-key", "anthropic-version")
        with tempfile.TemporaryDirectory() as directory, provider_fixture(
                payload=json.dumps(self.response()).encode(), capture_headers=captured) as (url, received):
            root = Path(directory)
            with self.transport(root, url) as relay:
                self.assertEqual(self.send(relay, path="/anthropic/v1/messages", version=None)[0], 200)
            self.assertEqual(received[0][2], {"x-api-key": "fixture-upstream-key", "anthropic-version": None})

    def test_missing_invalid_or_wrong_family_usage_withholds_reply_and_stops_retry(self):
        missing = self.response()["usage"].copy()
        missing.pop("cache_creation_input_tokens")
        invalid = {**self.response()["usage"], "cache_read_input_tokens": True}
        for usage in (None, missing, invalid, {"prompt_tokens": 481, "completion_tokens": 44}):
            response = self.response()
            response["usage"] = usage
            with self.subTest(usage=usage), tempfile.TemporaryDirectory() as directory, provider_fixture(
                    payload=json.dumps(response).encode()) as (url, received):
                root = Path(directory)
                with self.transport(root, url) as relay:
                    self.assertEqual(self.send(relay)[0], 400)
                    self.assertEqual(self.send(relay)[0], 400)
                summary = summarize_journal(root / "journal.jsonl")
                self.assertEqual(summary["upstream_attempts"], 1)
                self.assertEqual(summary["local_requests"], 2)
                self.assertEqual(summary["unknown_usage_attempts"], 1)
                self.assertEqual(len(received), 1)

    def test_cache_counts_can_exceed_post_response_budget_without_becoming_free(self):
        with tempfile.TemporaryDirectory() as directory, provider_fixture(
                payload=json.dumps(self.response()).encode()) as (url, received):
            root = Path(directory)
            with self.transport(root, url, reported_token_stop=524) as relay:
                self.assertEqual(self.send(relay)[0], 400)
                self.assertEqual(self.send(relay)[0], 400)
            self.assertEqual(summarize_journal(root / "journal.jsonl")["known_reported_tokens"], 525)
            self.assertEqual(len(received), 1)
            # A provider attempt plus its denied SDK retry is deliberately not
            # a single-request diagnosis, even though both budget stops are known.
            self.assertEqual(diagnose_single_request_journal(root / "journal.jsonl")["classification"],
                             "MULTI_REQUEST_JOURNAL_UNATTRIBUTED")
            self.assertEqual(relay.summary()["stop_reason"], "reported_token_stop")

    def test_wrong_auth_headers_and_contracts_never_reach_upstream(self):
        with tempfile.TemporaryDirectory() as directory, provider_fixture(
                payload=json.dumps(self.response()).encode()) as (url, received):
            root = Path(directory)
            with self.transport(root, url) as relay:
                self.assertEqual(self.send(relay, key="wrong-local-key")[0], 401)
                self.assertEqual(self.send(relay, version="2023-6-01")[0], 400)
                self.assertEqual(self.send(relay, extra_headers={"anthropic-beta": "unqualified-beta"})[0], 400)
                for changes in ({"path": "/v1/chat/completions"}, {"n": 1}, {"stream": True},
                                {"prompt": [1]}, {"best_of": 2}, {"messages": []},
                                {"max_tokens": 1025}, {"max_completion_tokens": 1025},
                                {"model": "another-model"}):
                    with self.subTest(changes=changes):
                        self.assertEqual(self.send(relay, **changes)[0], 400)
            self.assertEqual(received, [])
            self.assertEqual(summarize_journal(root / "journal.jsonl")["upstream_attempts"], 0)

    def test_multiple_samples_fail_before_journal_creation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaisesRegex(ValueError, "multi-sample"):
                self.transport(root, "http://127.0.0.1:9/v1/chat/completions", max_samples=2)
            self.assertFalse((root / "journal.jsonl").exists())

    def test_unknown_stop_and_large_content_diagnostics_remain_bounded(self):
        value = self.response()
        value["stop_reason"] = "PRIVATE_STOP_VALUE"
        value["content"] *= 9
        view = completion_shape(value, request_contract="messages")
        self.assertEqual(view["stop_reason"], "other")
        self.assertEqual(view["block_count"], 18)
        self.assertFalse(view["complete"])
        self.assertEqual(view["tool_call_count"], 8)
        self.assertNotIn("PRIVATE", json.dumps(view))


class CompletionShapeTests(unittest.TestCase):
    def test_missing_or_structured_content_stays_distinct_from_empty_text(self):
        for value in (None, {}, {'choices': None}, {'choices': 'not a list'}):
            self.assertIsNone(completion_shape(value))
        rows = completion_shape({'choices': [
            {'message': {'content': ''}}, {'message': {'content': None}},
            {'message': {'content': [{'text': 'private'}]}},
            {'message': {'content': 'a\U0001f600'}}]})['choices']
        self.assertEqual([r['content_characters'] for r in rows], [0, None, None, 2])
        self.assertEqual([r['content_kind'] for r in rows], ['text', 'null', 'list', 'text'])
        self.assertTrue(all(r['reasoning_content_characters'] is None for r in rows))

    def test_untrusted_labels_and_large_choice_lists_are_bounded_and_redacted(self):
        result = completion_shape({'choices': [
            {'finish_reason': 'PRIVATE_UNRECOGNIZED_LABEL'},
            {'finish_reason': {'private': 'untrusted'}}, 5, {'message': False},
            {'message': {'content': 'unobserved'}}]})
        self.assertEqual(result['choice_count'], 5)
        self.assertFalse(result['complete'])
        self.assertEqual(len(result['choices']), 4)
        self.assertEqual([r.get('finish_reason') for r in result['choices']], ['other', 'other', None, None])
        self.assertNotIn('PRIVATE_UNRECOGNIZED_LABEL', json.dumps(result))
        self.assertNotIn('unobserved', json.dumps(result))


class JournalAccountingTests(unittest.TestCase):
    def summarize(self, records, *, tail=""):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "journal.jsonl"
            path.write_text("".join(json.dumps(row)+"\n" for row in records)+tail, encoding="utf-8")
            return summarize_journal(path)

    def test_reserved_but_unreturned_attempt_is_unknown_not_free(self):
        summary = self.summarize([dict(event="opened"), dict(event="dispatch_reserved", attempt=1)])
        self.assertEqual(summary, dict(upstream_attempts=1, known_reported_tokens=0,
            unknown_usage_attempts=1, pending_attempts=1, journal_closed=False, local_requests=None))

    def test_reported_lower_bound_and_pending_request_survive_without_close(self):
        summary = self.summarize([dict(event="opened"), dict(event="dispatch_reserved", attempt=1),
            dict(event="upstream_returned", attempt=1, usage=dict(input_tokens=11, output_tokens=17, total_tokens=28)),
            dict(event="dispatch_reserved", attempt=2)])
        self.assertEqual(summary["known_reported_tokens"], 28)
        self.assertEqual(summary["unknown_usage_attempts"], 1)
        self.assertEqual(summary["pending_attempts"], 1)

    def test_duplicate_terminal_and_forged_closed_totals_are_rejected(self):
        prefix = [dict(event="opened"), dict(event="dispatch_reserved", attempt=1),
                  dict(event="upstream_unknown", attempt=1)]
        for extra in (dict(event="upstream_returned", attempt=1),
                      dict(event="closed", upstream_attempts=0, known_reported_tokens=0, unknown_usage_attempts=0)):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                self.summarize(prefix+[extra])

    def test_truncated_tail_is_not_silently_ignored(self):
        with self.assertRaises(ValueError):
            self.summarize([dict(event="opened")], tail='{"event":"dispatch_reserved"')

    def test_invalid_or_empty_usage_is_not_zero_filled(self):
        for usage in ({}, dict(input_tokens=1, output_tokens=2, total_tokens=2),
                      dict(input_tokens=True, output_tokens=2, total_tokens=3)):
            with self.subTest(usage=usage), self.assertRaises(ValueError):
                self.summarize([dict(event="opened"), dict(event="dispatch_reserved", attempt=1),
                                dict(event="upstream_returned", attempt=1, usage=usage)])
        with self.assertRaises(ValueError):
            self.summarize([dict(event="opened"), dict(event="dispatch_reserved", attempt=1),
                dict(event="upstream_unknown", attempt=1, usage=dict(input_tokens=0, output_tokens=0, total_tokens=0))])


class JournalDiagnosisTests(unittest.TestCase):
    def diagnose(self, records, *, tail=""):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "journal.jsonl"
            path.write_text("".join(json.dumps(row)+"\n" for row in records)+tail, encoding="utf-8")
            return diagnose_single_request_journal(path)

    def paid_stop(self):
        return [dict(event="opened", limits=dict(reported_token_stop=27)),
                dict(event="dispatch_reserved", attempt=1),
                dict(event="upstream_returned", attempt=1, status=200,
                     usage=dict(input_tokens=11, output_tokens=17, total_tokens=28),
                     stop_reason="reported_token_stop"),
                dict(event="local_denied", reason="reported_token_stop"),
                dict(event="closed", upstream_attempts=1, known_reported_tokens=28,
                     unknown_usage_attempts=0, local_requests=1, stop_reason="reported_token_stop")]

    def test_pending_and_unknown_attempts_remain_unassessed(self):
        prefix = [dict(event="opened"), dict(event="dispatch_reserved", attempt=1)]
        for records in (prefix, prefix + [dict(event="upstream_unknown", attempt=1),
                dict(event="closed", upstream_attempts=1, known_reported_tokens=0,
                     unknown_usage_attempts=1, local_requests=1)]):
            with self.subTest(records=records):
                result = self.diagnose(records)
                self.assertEqual(result["classification"], "INCOMPLETE_OR_UNKNOWN_OUTCOME")
                self.assertEqual(result["model_output_validity"], "NOT_ASSESSED")
                self.assertEqual(result["accounting"]["unknown_usage_attempts"], 1)

    def test_zero_upstream_attempts_do_not_claim_a_model_failure(self):
        result = self.diagnose([dict(event="opened"), dict(event="local_denied", reason="wall_limit"),
            dict(event="closed", upstream_attempts=0, known_reported_tokens=0,
                 unknown_usage_attempts=0, local_requests=1)])
        self.assertEqual(result["classification"], "NO_UPSTREAM_DISPATCH")

    def test_budget_diagnosis_requires_matching_order_reasons_and_strict_overshoot(self):
        for change in ("limit_missing", "limit_malformed", "limit_bool", "limit_equal",
                       "denial_before_return", "wrong_denial", "wrong_return", "wrong_close"):
            rows = self.paid_stop()
            if change == "limit_missing":
                rows[0].pop("limits")
            elif change == "limit_malformed":
                rows[0]["limits"] = []
            elif change == "limit_bool":
                rows[0]["limits"]["reported_token_stop"] = True
            elif change == "limit_equal":
                rows[0]["limits"]["reported_token_stop"] = 28
            elif change == "denial_before_return":
                rows[2], rows[3] = rows[3], rows[2]
            else:
                row, field = {"wrong_denial": (3, "reason"), "wrong_return": (2, "stop_reason"),
                              "wrong_close": (4, "stop_reason")}[change]
                rows[row][field] = "different_stop"
            with self.subTest(change=change):
                self.assertEqual(self.diagnose(rows)["classification"], "LOCAL_DENIAL_UNATTRIBUTED")

    def test_invalid_or_truncated_journals_are_rejected(self):
        for rows, tail in ((self.paid_stop(), "{"),
                           ([dict(event="opened")], '{"event":"dispatch_reserved"'),
                           (self.paid_stop() + [dict(event="opened")], "")):
            with self.subTest(rows=rows, tail=tail), self.assertRaises(ValueError):
                self.diagnose(rows, tail=tail)

    def test_large_journal_is_rejected_before_accounting(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "journal.jsonl"
            path.write_bytes(b"x" * 1_000_001)
            with self.assertRaisesRegex(ValueError, "read bound"):
                diagnose_single_request_journal(path)


if __name__ == "__main__":
    unittest.main()
