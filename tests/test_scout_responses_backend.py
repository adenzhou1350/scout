import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import scout_openai_backend as backend


def response(text='{"decision":"no_lead"}'):
    return {"object": "response", "status": "completed", "error": None,
        "output": [{"type": "reasoning", "summary": [{"text": "private reasoning"}],
                     "encrypted_content": "private encrypted reasoning"},
                {"type": "message", "role": "assistant", "status": "completed",
                     "content": [{"type": "output_text", "text": text}]}],
        "usage": {"input_tokens": 11, "output_tokens": 17, "total_tokens": 28,
                   "input_tokens_details": {"cached_tokens": 5},
                   "output_tokens_details": {"reasoning_tokens": 3}}}


class ResponsesBackendTests(unittest.TestCase):
    def decode(self, data):
        return backend.decode_responses_answer(json.dumps(data).encode())

    def test_visible_output_and_standard_inclusive_usage_only(self):
        data = response()
        data["output"][1]["content"] = [{"type": "output_text", "text": "first"},
                                         {"type": "output_text", "text": "second"}]
        out = self.decode(data)
        self.assertTrue(out["ok"])
        self.assertEqual(out["text"], "firstsecond")
        self.assertEqual(out["finish_reason"], "stop")
        self.assertEqual(out["usage"], {"input_tokens": 11, "output_tokens": 17,
            "total_tokens": 28, "cached_input_tokens": 5, "cache_creation_input_tokens": None,
            "reported_reasoning_output_tokens": 3})
        self.assertNotIn("private", json.dumps(out))
        self.assertEqual(out["tools_advertised"], 0)
        self.assertEqual(out["tool_calls_executed"], 0)

    def test_missing_or_invalid_usage_is_unknown_without_rejecting_visible_answer(self):
        for usage in (None, {}, {"input_tokens": True, "output_tokens": 2},
                      {"input_tokens": 2, "output_tokens": -1}):
            with self.subTest(usage=usage):
                data = response()
                data["usage"] = usage
                out = self.decode(data)
                self.assertTrue(out["ok"])
                self.assertIsNone(out["usage"])
        data = response()
        data["usage"].pop("input_tokens_details")
        data["usage"].pop("output_tokens_details")
        out = self.decode(data)
        self.assertIsNone(out["usage"]["cached_input_tokens"])
        self.assertIsNone(out["usage"]["reported_reasoning_output_tokens"])

    def test_reasoning_is_a_subset_not_an_additional_charge(self):
        for value in (None, True, -1, 18, 2.5, "private"):
            with self.subTest(value=value):
                data = response()
                data["usage"]["output_tokens_details"]["reasoning_tokens"] = value
                out = self.decode(data)
                self.assertEqual(out["usage"]["total_tokens"], 28)
                self.assertIsNone(out["usage"]["reported_reasoning_output_tokens"])

    def test_incomplete_output_retains_visible_partial_text_and_usage(self):
        data = response('{"decision":')
        data.update(status="incomplete", incomplete_details={"reason": "max_output_tokens"})
        data["output"][1]["status"] = "incomplete"
        out = self.decode(data)
        self.assertFalse(out["ok"])
        self.assertEqual(out["finish_reason"], "length")
        self.assertEqual(out["text"], '{"decision":')
        self.assertEqual(out["usage"]["total_tokens"], 28)
        self.assertEqual(out["error"], "incomplete_response")
        self.assertFalse(out["retryable"])

    def test_completed_status_does_not_accept_refusal_error_or_partial_message(self):
        examples = []
        refused = response()
        refused["output"][1]["content"].append({"type": "refusal", "refusal": "private refusal"})
        examples.append(refused)
        errored = response()
        errored["error"] = {"message": "private provider diagnostics"}
        examples.append(errored)
        partial = response()
        partial["output"][1]["status"] = "in_progress"
        examples.append(partial)
        for status in ("failed", "cancelled", "queued", "in_progress"):
            data = response()
            data["status"] = status
            examples.append(data)
        for data in examples:
            with self.subTest(data=data):
                out = self.decode(data)
                self.assertFalse(out["ok"])
                self.assertFalse(out["retryable"])
                self.assertNotEqual(out["finish_reason"], "stop")
                self.assertNotIn("private", json.dumps(out))

    def test_reasoning_only_and_empty_completed_answers_are_not_success(self):
        for items in ([], [response()["output"][0]],
                      [response("   ")["output"][1]]):
            data = response()
            data["output"] = items
            self.assertFalse(self.decode(data)["ok"])

    def test_returned_tools_are_rejected_without_losing_reported_usage(self):
        for kind in ("function_call", "web_search_call", "computer_call", "custom_tool_call"):
            with self.subTest(kind=kind):
                data = response()
                data["output"].append({"type": kind, "arguments": "private tool arguments"})
                with self.assertRaisesRegex(backend.contract.BackendError,
                                            "^unexpected_tool_call$") as caught:
                    self.decode(data)
                self.assertEqual(caught.exception._scout_final_usage["total_tokens"], 28)

    def test_malformed_output_cannot_be_mistaken_for_an_answer(self):
        variants = []
        for field, value in (("object", "chat.completion"), ("status", "unknown"),
                             ("output", {}), ("output", [None])):
            data = response()
            data[field] = value
            variants.append(data)
        for field, value in (("role", "user"), ("status", "unknown"), ("content", None),
                             ("content", [{"type": "output_text", "text": []}]) ):
            data = response()
            data["output"][1][field] = value
            variants.append(data)
        for data in variants:
            with self.subTest(data=data), self.assertRaises(backend.contract.BackendError) as caught:
                self.decode(data)
            self.assertEqual(caught.exception._scout_final_usage["total_tokens"], 28)
        for raw in (b"not json", b"[]"):
            with self.assertRaises(backend.contract.BackendError):
                backend.decode_responses_answer(raw)

    def test_format_selection_is_finite_explicit_and_rejects_ignored_controls(self):
        base = {"endpoint": "https://fixture.invalid/v1/responses", "model": "m", "alias": "local"}
        self.assertNotIn("api_format", backend.parse_config(json.dumps(base)))
        for format in ("responses", "chat_completions"):
            value = {**base, "api_format": format}
            self.assertEqual(backend.parse_config(json.dumps(value))["api_format"], format)
        for format in (None, True, [], {}, "Responses", "auto"):
            with self.subTest(format=format), self.assertRaises(backend.contract.BackendError):
                backend.parse_config(json.dumps({**base, "api_format": format}))
        with self.assertRaises(backend.contract.BackendError):
            backend.parse_config(json.dumps({**base, "api_format": "responses",
                                              "thinking_mode": "disabled"}))

    def test_responses_through_real_http_and_queue_preserve_failure_accounting(self):
        from tests.test_kimi_scout import packet, result, scout
        from tests.test_scout_comparison_transport import provider_fixture

        cases = [("accepted", response(json.dumps(result())), 200, "REVIEW"),
                 ("length", response(""), 200, "FAILED"),
                 ("tool", response(json.dumps(result())), 200, "FAILED"),
                 ("denied", response(), 403, "FAILED")]
        cases[1][1].update(status="incomplete", incomplete_details={"reason": "max_output_tokens"})
        cases[2][1]["output"].append({"type": "function_call", "arguments": "private tool arguments"})
        for label, incoming, status, state in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as directory, provider_fixture(
                status=status, payload=json.dumps(incoming).encode()
            ) as (endpoint, requests):
                root = Path(directory)
                scout.initialize(root)
                config = root / "provider.json"
                config.write_text(json.dumps({"endpoint": endpoint.replace("/chat/completions", "/responses"),
                    "model": "fixture-model", "alias": "local", "allow_http": True, "api_key": "private-upstream-key",
                    "api_format": "responses", "reasoning_effort": "low"}))
                pool = backend.BackendPool(config)
                scout.enqueue(root, packet("public source"))
                job = scout.claim(root, 0, 0, 4096)
                receipt = scout.execute(root, job, sys.executable, 10, 4096, pool)
                self.assertEqual(len(requests), 1)
                path, wire, authorization = requests[0]
                sent = json.loads(wire)
                self.assertEqual(path, "/v1/responses")
                self.assertEqual(authorization, "Bearer private-upstream-key")
                self.assertEqual(sent["instructions"], backend.contract.SYSTEM_PROMPT)
                self.assertEqual(sent["max_output_tokens"], 4096)
                self.assertEqual(sent["reasoning"], {"effort": "low"})
                self.assertEqual(sent["tools"], [])
                self.assertIs(sent["store"], False)
                self.assertIs(sent["stream"], False)
                for key in ("messages", "max_tokens", "n", "thinking", "previous_response_id"):
                    self.assertNotIn(key, sent)
                self.assertEqual(receipt["state"], state)
                self.assertEqual(receipt["backend_request_controls"], {"provider_type": "openai_http",
                    "configured_reasoning_effort": "low", "configured_api_format": "responses"})
                stored = json.loads((root / "results" / f"{job['id']}.json").read_text())
                self.assertEqual(stored["backend_request_controls"], receipt["backend_request_controls"])
                self.assertNotIn("private", json.dumps(receipt))
                if status == 200:
                    self.assertEqual(receipt["charge_basis"], "provider_report")
                    self.assertEqual(receipt["charged_tokens_or_reservation"], 28)
                    if label == "length":
                        self.assertEqual(receipt["failure_scope"], "answer")
                    if label == "tool":
                        self.assertEqual(receipt["error"], "unexpected_tool_call")
                else:
                    self.assertEqual(receipt["provider_http_status"], 403)
                    self.assertEqual(receipt["charge_basis"], "reservation")
                pool.close()

    def test_transport_rejects_oversized_responses(self):
        data = response("x" * (backend.contract.MAX_OUTPUT_CHARS + 1))
        with self.assertRaisesRegex(backend.contract.BackendError, "^output_too_large$"):
            self.decode(data)
        with self.assertRaisesRegex(backend.contract.BackendError, "^output_too_large$"):
            backend.decode_responses_answer(b" " * (backend.MAX_RESPONSE_BYTES + 1))


if __name__ == "__main__":
    unittest.main()
