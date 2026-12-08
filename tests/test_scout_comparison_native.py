"""Explicit token-completion admission over real loopback HTTP."""
import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
import urllib.error
import urllib.request

import test_scout_comparison_transport as support
from scout_comparison_transport import completion_shape, summarize_journal

provider_fixture = support.provider_fixture


def native_completion(usage=True):
    value = dict(model="fixture-model", choices=[dict(text="SCORE: 0.75", finish_reason="stop")])
    if usage:
        value["usage"] = dict(prompt_tokens=11, completion_tokens=17,
                              prompt_tokens_details=dict(cached_tokens=5))
    return json.dumps(value).encode()


@unittest.skipUnless(importlib.util.find_spec("httpx"), "optional HTTP dependency unavailable")
class NativeCompletionTests(unittest.TestCase):
    transport = support.ComparisonHTTPTests.transport
    events = support.ComparisonHTTPTests.events

    def send(self, relay, *, path="/completions", raw=None, **changes):
        body = dict(model="fixture-model", prompt=[0, 14, 248046], max_tokens=300,
                    n=1, stream=False, stop_token_ids=[248046], ignore_eos=True,
                    add_special_tokens=False, temperature=1.0, top_p=0.95,
                    top_k=20, min_p=0.0, presence_penalty=1.5, repetition_penalty=1.0)
        body.update(changes)
        raw = json.dumps(body).encode() if raw is None else raw
        request = urllib.request.Request(relay.base_url + path, data=raw,
            headers={"Authorization": "Bearer " + relay.api_key, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as error:
            with error:
                return error.code, error.read()

    def test_exact_request_bytes_endpoint_and_numeric_usage(self):
        payload = native_completion()
        with tempfile.TemporaryDirectory() as directory, provider_fixture(payload=payload) as (url, received):
            root = Path(directory)
            endpoint = url.replace("/chat/completions", "/completions")
            with self.transport(root, endpoint, request_contract="token-completions") as relay:
                raw = b'{ "model":"fixture-model", "prompt":[0,14,248046], "max_tokens":300,"temperature":1.0,"stop_token_ids":[248046],"ignore_eos":true,"add_special_tokens":false}'
                self.assertEqual(self.send(relay, raw=raw), (200, payload))
            self.assertEqual(received, [("/v1/completions", raw, "Bearer fixture-upstream-key")])
            rows = self.events(root)
            self.assertEqual(rows[0]["request_contract"], "token-completions")
            self.assertEqual(rows[1]["request_sha256"], hashlib.sha256(raw).hexdigest())
            self.assertEqual(rows[2]["usage"]["cached_input_tokens"], 5)
            self.assertEqual(rows[2]["completion_shape"]["choices"][0], {
                "finish_reason":"stop", "content_kind":"text", "content_characters":11})
            self.assertEqual(summarize_journal(root / "journal.jsonl"), dict(
                upstream_attempts=1, known_reported_tokens=28, unknown_usage_attempts=0,
                pending_attempts=0, journal_closed=True, local_requests=1))
            self.assertNotIn("SCORE: 0.75", (root / "journal.jsonl").read_text())

    def test_opt_in_and_route_are_both_required(self):
        for contract, path in [("chat", "/completions"), ("token-completions", "/chat/completions")]:
            with self.subTest(contract=contract), tempfile.TemporaryDirectory() as directory, provider_fixture() as (url, received):
                root = Path(directory)
                with self.transport(root, url, request_contract=contract) as relay:
                    self.assertEqual(self.send(relay, path=path)[0], 400)
                self.assertEqual(received, [])
                self.assertEqual(summarize_journal(root / "journal.jsonl")["upstream_attempts"], 0)

    def test_invalid_or_mixed_requests_never_reach_upstream(self):
        changes = [{"prompt":x} for x in ["text", [], [[1, 2]], [True], [-1], [1.0], None]]
        changes += [{field: []} for field in ["messages", "tools", "tool_choice", "functions", "function_call"]]
        changes += [{"max_tokens":301}, {"max_completion_tokens":300},
                    {"n":2}, {"stream":True}, {"model":"other"},
                    {"best_of":2}, {"best_of":1}]
        with tempfile.TemporaryDirectory() as directory, provider_fixture() as (url, received):
            root = Path(directory)
            with self.transport(root, url, request_contract="token-completions") as relay:
                for change in changes:
                    with self.subTest(change=change):
                        self.assertEqual(self.send(relay, **change)[0], 400)
            self.assertEqual(received, [])
            self.assertEqual(summarize_journal(root / "journal.jsonl")["upstream_attempts"], 0)

    def test_error_or_unknown_usage_stops_followup_upstream(self):
        for status, payload, expected_unknown in [(503, b'{"error":"fixture unavailable"}', 1),
                                                   (200, native_completion(False), 1)]:
            with self.subTest(status=status), tempfile.TemporaryDirectory() as directory, provider_fixture(status=status, payload=payload) as (url, received):
                root = Path(directory)
                with self.transport(root, url, request_contract="token-completions") as relay:
                    actual_status, actual_body = self.send(relay)
                    self.assertEqual(actual_status, status if status != 200 else 400)
                    if status != 200:
                        self.assertEqual(actual_body, payload)
                    self.assertEqual(self.send(relay)[0], 400)
                self.assertEqual(len(received), 1)
                summary = summarize_journal(root / "journal.jsonl")
                self.assertEqual(summary["unknown_usage_attempts"], expected_unknown)
                self.assertEqual(summary["local_requests"], 2)

    def test_known_token_overshoot_and_request_limit_stay_enforced(self):
        for changes, first in [({"reported_token_stop":27}, 400), ({"max_requests":1}, 200)]:
            with self.subTest(changes=changes), tempfile.TemporaryDirectory() as directory, provider_fixture(payload=native_completion()) as (url, received):
                root = Path(directory)
                with self.transport(root, url, request_contract="token-completions", **changes) as relay:
                    self.assertEqual(self.send(relay)[0], first)
                    self.assertEqual(self.send(relay)[0], 400)
                self.assertEqual(len(received), 1)
                self.assertEqual(summarize_journal(root / "journal.jsonl")["known_reported_tokens"], 28)

    def test_invalid_contract_does_not_create_journal(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for value in [None, "unknown", [], True]:
                with self.subTest(value=value), self.assertRaises(ValueError):
                    self.transport(root, "http://127.0.0.1:1/v1/completions", request_contract=value)
                self.assertFalse((root / "journal.jsonl").exists())

    def test_native_diagnostics_remain_bounded_and_content_free(self):
        value = dict(choices=[dict(text="PRIVATE_NATIVE_SENTINEL", finish_reason="PRIVATE_LABEL")]*5)
        result = completion_shape(value, request_contract="token-completions")
        self.assertEqual(result["choice_count"], 5)
        self.assertEqual(len(result["choices"]), 4)
        self.assertFalse(result["complete"])
        self.assertEqual(result["choices"][0]["finish_reason"], "other")
        self.assertNotIn("PRIVATE_", json.dumps(result))
        for content, kind in [(None, "null"), ([], "other"), ({}, "other")]:
            row = completion_shape(dict(choices=[dict(text=content)]), request_contract="token-completions")
            self.assertEqual(row["choices"][0]["content_kind"], kind)


if __name__ == "__main__":
    unittest.main()
