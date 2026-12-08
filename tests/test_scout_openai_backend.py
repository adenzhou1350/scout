import asyncio
import json
import sys
import tempfile
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import scout_openai_backend as backend


def answer(**kwargs):
    return json.dumps(dict(choices=[dict(message=dict(content='{"decision":"no_lead"}',
        reasoning_content="private reasoning not returned"), finish_reason="stop")], **kwargs)).encode()


class BackendTests(unittest.TestCase):
    def test_reasoning_only_limit_preserves_failed_usage_without_double_charge(self):
        from tests.test_kimi_scout import packet, scout

        data = json.loads(answer(usage={"prompt_tokens": 37, "completion_tokens": 8192,
            "completion_tokens_details": {"reasoning_tokens": 8192}}))
        data["choices"][0]["message"]["content"] = ""
        data["choices"][0]["finish_reason"] = "length"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scout.initialize(root)
            config = root / "provider.json"
            config.write_text(json.dumps({"endpoint": "https://test.invalid/v1",
                "model": "m", "alias": "local", "thinking_mode": "disabled"}))
            pool = backend.BackendPool(config)
            scout.enqueue(root, packet())
            job = scout.claim(root, 0, 0, 8192)
            calls = []

            async def limited(*args):
                calls.append(True)
                return backend.decode_answer(json.dumps(data).encode())

            with patch.object(backend, "complete", limited):
                receipt = scout.execute(root, job, sys.executable, 30, 8192, pool)
            self.assertEqual(calls, [True])
            self.assertEqual(receipt["state"], "FAILED")
            self.assertEqual(receipt["error"], "incomplete_response")
            self.assertEqual(receipt["charge_basis"], "provider_report")
            self.assertEqual(receipt["charged_tokens_or_reservation"], 8229)
            self.assertEqual(receipt["backend_request_controls"]["configured_thinking_mode"], "disabled")
            self.assertEqual(receipt["token_accounting"]["reported_usage"].get("reported_reasoning_output_tokens"), 8192)
            with scout.connect(root) as db:
                row = db.execute("SELECT state,result FROM jobs WHERE id=?", (job["id"],)).fetchone()
            self.assertEqual(row["state"], "FAILED")
            self.assertEqual(json.loads(row["result"])["usage"].get("reported_reasoning_output_tokens"), 8192)

    def test_reasoning_accounting_rejects_non_subset_or_untrusted_values(self):
        from tests.test_kimi_scout import scout

        for incoming in [-1, 6, True, 1.5, "private", None]:
            with self.subTest(incoming=incoming):
                result = scout.usage_counters({"input_tokens": 3, "output_tokens": 5,
                    "total_tokens": 8, "reported_reasoning_output_tokens": incoming, "extra": "private"})
                self.assertIsNone(result.get("reported_reasoning_output_tokens"))
                self.assertEqual(result["total_tokens"], 8)
                self.assertNotIn("private", json.dumps(result))
        for reasoning in [0, 5]:
            self.assertEqual(scout.usage_counters({"output_tokens": 5,
                "reported_reasoning_output_tokens": reasoning}).get("reported_reasoning_output_tokens"), reasoning)
        self.assertIsNone(scout.usage_counters({"reported_reasoning_output_tokens": 0}))

    def test_missing_transport_preserves_queue_and_existing_circuit(self):
        from tests.test_kimi_scout import scout, packet

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scout.initialize(root)
            job_id = scout.enqueue(root, packet("preflight"))
            config = root / "provider.json"
            config.write_text(json.dumps(dict(
                endpoint="http://127.0.0.1:1/v1/chat/completions",
                model="not-called", alias="local", allow_http=True)))
            circuit = root / "provider-circuit-local.json"
            scout.write_json(circuit, dict(failures=1, answer_failures=0,
                                          cycles=2, until=1300.0))
            before_circuit = circuit.read_bytes()
            with scout.connect(root) as db:
                before_job = tuple(db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())
            arguments = SimpleNamespace(
                root=root, hours=0, concurrency=1, max_jobs=0, token_budget=0,
                feeds=None, github_auth=False, poll_seconds=300, output_tokens=256,
                timeout=15, error_cooldown_seconds=60, kimi_python=sys.executable,
                once=True, openai_backend_config=config, provider_circuit_key="local")
            with patch.object(scout.time, "time", return_value=1000.0), patch.object(
                backend, "import_module", side_effect=ModuleNotFoundError("private detail")
            ):
                with self.assertRaisesRegex(backend.contract.BackendError,
                                            "^missing_http_backend_dependency$"):
                    scout.run(arguments)
            with scout.connect(root) as db:
                after_job = tuple(db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())
            self.assertEqual(after_job, before_job)
            self.assertEqual(circuit.read_bytes(), before_circuit)
            runtime = json.loads((root / "runtime.json").read_text())
            self.assertEqual(runtime["state"], "STOPPED")
            self.assertEqual(runtime["attempted_this_run"], 0)
            self.assertIn("infrastructure failure", runtime["reason"])
            self.assertNotIn("private detail", json.dumps(runtime))
            self.assertFalse((root / "results" / f"{job_id}.request.json").exists())

    def test_missing_transport_fails_before_pool_can_claim_work(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "provider.json"
            config.write_text(json.dumps(dict(
                endpoint="http://127.0.0.1:1/v1/chat/completions",
                model="not-called", alias="local", allow_http=True)))
            with patch.object(backend, "import_module",
                              side_effect=ModuleNotFoundError("missing transport")) as load:
                with self.assertRaisesRegex(backend.contract.BackendError,
                                            "^missing_http_backend_dependency$"):
                    backend.BackendPool(config)
            load.assert_called_once_with("httpx")

    def test_explicit_provider_switch_preserves_failures_and_uses_real_http(self):
        from tests.test_kimi_scout import scout, packet, result

        requests = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append((self.path, body["model"]))
                denied = body["model"] == "denied"
                payload = (b"upstream unavailable" if denied else json.dumps(dict(
                    choices=[dict(message=dict(content=json.dumps(result())), finish_reason="stop")],
                    usage=dict(prompt_tokens=23, completion_tokens=41),
                )).encode())
                self.send_response(503 if denied else 200)
                self.send_header("Content-Type", "text/plain" if denied else "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                scout.initialize(root)
                ids = [scout.enqueue(root, packet(str(i))) for i in range(3)]
                config = root / "provider.json"
                def arguments(key):
                    return SimpleNamespace(root=root, hours=0, concurrency=1, max_jobs=0,
                        token_budget=0, feeds=None, github_auth=False, poll_seconds=300,
                        output_tokens=256, timeout=15, error_cooldown_seconds=60,
                        kimi_python=sys.executable, once=True, openai_backend_config=config,
                        provider_circuit_key=key, return_summary_only=True)

                config.write_text(json.dumps(dict(
                    endpoint=f"http://127.0.0.1:{server.server_port}/v1/chat/completions",
                    model="denied", alias="original", allow_http=True)))
                with patch.object(scout.time, "time", return_value=1000.0):
                    failed = scout.run(arguments("original"))
                    self.assertEqual(failed["runtime"]["attempted_this_run"], 2)
                    circuit = root / "provider-circuit-original.json"
                    before = circuit.read_bytes()
                    repeat = scout.run(arguments("original"))
                    self.assertEqual(repeat["runtime"]["attempted_this_run"], 0)
                    self.assertEqual(len(requests), 2)
                    config.write_text(json.dumps(dict(
                        endpoint=f"http://127.0.0.1:{server.server_port}/v1/chat/completions",
                        model="available", alias="alternative", allow_http=True)))
                    recovered = scout.run(arguments("alternative"))
                self.assertEqual(recovered["runtime"]["attempted_this_run"], 1)
                self.assertEqual(circuit.read_bytes(), before)
                self.assertEqual(requests, [('/v1/chat/completions', model)
                                           for model in ('denied', 'denied', 'available')])
                with scout.connect(root) as db:
                    states = dict(db.execute("SELECT id,state FROM jobs"))
                self.assertEqual(states, dict(zip(ids, ('FAILED', 'FAILED', 'REVIEW'))))
                receipt = json.loads((root / "results" / (ids[-1] + ".json")).read_text())
                self.assertEqual(receipt["result"]["model"], "alternative")
                self.assertEqual(receipt["charged_tokens_or_reservation"], 64)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)
            self.assertFalse(thread.is_alive())

    def test_live_local_http_controls_survive_success_and_failure_without_retries(self):
        from tests.test_kimi_scout import scout, packet, result

        requests = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                size = int(self.headers["Content-Length"])
                body = json.loads(self.rfile.read(size))
                requests.append(body)
                denied = body["model"] == "denied"
                payload = (b"private provider failure" if denied else json.dumps(dict(
                    choices=[dict(message=dict(content=json.dumps(result())), finish_reason="stop")],
                    usage=dict(prompt_tokens=23, completion_tokens=41),
                    configured_reasoning_effort="provider-must-not-control-this",
                )).encode())
                self.send_response(503 if denied else 200)
                self.send_header("Content-Type", "text/plain" if denied else "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                scout.initialize(root)
                path = root / "provider.json"
                for model, effort in (("m", None), ("m", "none"), ("m", "low"), ("m", "high"),
                                      ("m", "max"), ("denied", "none"), ("denied", "low")):
                    with self.subTest(model=model, effort=effort):
                        config = dict(endpoint=f"http://127.0.0.1:{server.server_port}/v1/chat/completions",
                            model=model, alias="local-test", allow_http=True)
                        if effort is not None:
                            config["reasoning_effort"] = effort
                        path.write_text(json.dumps(config))
                        pool = backend.BackendPool(path)
                        scout.enqueue(root, packet(f"{model}-{effort}"))
                        job = scout.claim(root, 0, 0, 4096)
                        before = len(requests)
                        receipt = scout.execute(root, job, sys.executable, 10, 4096, pool)
                        self.assertEqual(len(requests), before + 1)
                        if effort is None:
                            self.assertNotIn("reasoning_effort", requests[-1])
                        else:
                            self.assertEqual(requests[-1]["reasoning_effort"], effort)
                        self.assertEqual(receipt["backend_request_controls"], dict(
                            provider_type="openai_http", configured_reasoning_effort=effort))
                        stored = json.loads((root / "results" / f"{job['id']}.json").read_text())
                        self.assertEqual(stored["backend_request_controls"], receipt["backend_request_controls"])
                        self.assertNotIn("private provider failure", json.dumps(stored))
                        self.assertNotIn("provider-must-not-control-this", json.dumps(stored))
                        if model == "denied":
                            self.assertEqual(receipt["state"], "FAILED")
                            self.assertEqual(receipt["provider_http_status"], 503)
                            self.assertEqual(receipt["charge_basis"], "reservation")
                        else:
                            self.assertEqual(receipt["state"], "REVIEW")
                            self.assertEqual(receipt["charged_tokens_or_reservation"], 64)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)
            self.assertFalse(thread.is_alive())

    def test_absent_or_invalid_controls_are_unknown_not_inferred(self):
        from tests.test_kimi_scout import scout, packet, result

        for metadata in ({}, dict(provider_type="kimi", configured_reasoning_effort="low"),
                         dict(provider_type="openai_http"),
                         dict(provider_type="openai_http", configured_reasoning_effort=[]),
                         dict(provider_type="openai_http", configured_reasoning_effort="private")):
            with self.subTest(metadata=metadata), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                scout.initialize(root)
                scout.enqueue(root, packet("controls"))
                job = scout.claim(root, 0, 0, 4096)
                response = dict(ok=True, text=json.dumps(result()), finish_reason="stop",
                    usage=dict(total_tokens=64), tools_advertised=0, tool_calls_executed=0,
                    **metadata)
                pool = SimpleNamespace(run=lambda *args: SimpleNamespace(
                    returncode=0, stdout=json.dumps(response)))
                receipt = scout.execute(root, job, sys.executable, 10, 4096, pool)
                self.assertEqual(receipt["state"], "REVIEW")
                self.assertNotIn("backend_request_controls", receipt)

    def test_existing_queue_validator_and_accounting_still_apply(self):
        from tests.test_kimi_scout import scout, packet, result
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scout.initialize(root)
            config = root / "provider.json"
            config.write_text(json.dumps(dict(endpoint="https://test.invalid/v1", model="m", alias="glm")))
            pool = backend.BackendPool(config)
            for valid in (True, False):
                scout.enqueue(root, packet(str(valid)))
                job = scout.claim(root, 0, 0, 16384)
                analysis = result()
                if not valid:
                    analysis["evidence"][0]["quote"] = "not in supplied source"
                async def completion(request, *args):
                    self.assertEqual(request["max_output_tokens"], 16384)
                    return dict(ok=True, text=json.dumps(analysis), finish_reason="stop",
                        usage=dict(input_tokens=100, output_tokens=700, total_tokens=800,
                                   reported_reasoning_output_tokens=600),
                        tools_advertised=0, tool_calls_executed=0)
                with patch.object(backend, "complete", completion):
                    receipt = scout.execute(root, job, sys.executable, 30, 16384, pool)
                self.assertEqual(receipt["state"], "REVIEW" if valid else "FAILED")
                self.assertEqual(receipt["charged_tokens_or_reservation"], 800)
                self.assertEqual(receipt["charge_basis"], "provider_report")
                self.assertEqual(receipt["backend_request_controls"], dict(
                    provider_type="openai_http", configured_reasoning_effort=None))
                if valid:
                    self.assertEqual(receipt["result"]["model"], "glm")
                    self.assertFalse(receipt["result"]["qualified"])
                    self.assertEqual(receipt["result"]["usage"]["reported_reasoning_output_tokens"], 600)
                else:
                    self.assertEqual(receipt["failure_scope"], "answer")

    def test_reasoning_budget_does_not_expand_default_kimi_contract(self):
        raw = json.dumps(dict(prompt="public", max_output_tokens=16384)).encode()
        with self.assertRaises(backend.contract.BackendError):
            backend.contract.read_request(raw)
        self.assertEqual(backend.read_request(json.loads(raw))["max_output_tokens"], 16384)
        raw = json.dumps(dict(prompt="public", max_output_tokens=32769)).encode()
        with self.assertRaises(backend.contract.BackendError):
            backend.read_request(json.loads(raw))

    def test_visible_answer_and_inclusive_usage_only(self):
        result = backend.decode_answer(answer(usage=dict(prompt_tokens=23, completion_tokens=41,
            total_tokens=64, reasoning_tokens=30)))
        self.assertTrue(result["ok"])
        self.assertNotIn("private reasoning not returned", json.dumps(result))
        # A top-level vendor field is not assumed to be the standard subset.
        self.assertIsNone(result["usage"]["reported_reasoning_output_tokens"])
        self.assertEqual(result["usage"]["total_tokens"], 64)
        self.assertIsNone(result["usage"]["cached_input_tokens"])

    def test_optional_reasoning_counter_is_numeric_subset_not_extra_charge(self):
        for finish in ("stop", "length"):
            data = json.loads(answer(usage=dict(prompt_tokens=23, completion_tokens=41,
                completion_tokens_details=dict(reasoning_tokens=30, private="never retain"))))
            data["choices"][0]["finish_reason"] = finish
            result = backend.decode_answer(json.dumps(data).encode())
            self.assertEqual(result["usage"]["reported_reasoning_output_tokens"], 30)
            self.assertEqual(result["usage"]["total_tokens"], 64)
            self.assertEqual(result["ok"], finish == "stop")
            self.assertNotIn("never retain", json.dumps(result))
            self.assertNotIn("private reasoning not returned", json.dumps(result))

    def test_missing_or_invalid_reasoning_counter_remains_unknown(self):
        for value in (None, {}, "secret", [], dict(reasoning_tokens=True),
                      dict(reasoning_tokens=-1), dict(reasoning_tokens=42),
                      dict(reasoning_tokens=1.0), dict(reasoning_tokens="30")):
            with self.subTest(details=value):
                result = backend.decode_answer(answer(usage=dict(prompt_tokens=23,
                    completion_tokens=41, completion_tokens_details=value)))
                self.assertIsNone(result["usage"]["reported_reasoning_output_tokens"])
                self.assertEqual(result["usage"]["total_tokens"], 64)
        for value in (0, 41):
            result = backend.decode_answer(answer(usage=dict(prompt_tokens=23,
                completion_tokens=41, completion_tokens_details=dict(reasoning_tokens=value))))
            self.assertEqual(result["usage"]["reported_reasoning_output_tokens"], value)
        result = backend.decode_answer(answer(usage=dict(prompt_tokens=-1, completion_tokens=41,
            completion_tokens_details=dict(reasoning_tokens=30))))
        self.assertIsNone(result["usage"])

    def test_truncation_not_success_and_usage_preserved(self):
        data = json.loads(answer(usage=dict(prompt_tokens=2, completion_tokens=256)))
        data["choices"][0]["finish_reason"] = "length"
        result = backend.decode_answer(json.dumps(data).encode())
        self.assertFalse(result["ok"])
        self.assertFalse(result["retryable"])
        self.assertEqual(result["usage"]["total_tokens"], 258)

    def test_tool_response_rejected(self):
        data = json.loads(answer())
        data["choices"][0]["message"]["tool_calls"] = [{"name": "run_shell"}]
        with self.assertRaisesRegex(backend.contract.BackendError, "unexpected_tool_call"):
            backend.decode_answer(json.dumps(data).encode())

    def test_rejected_complete_http_answers_keep_final_usage_without_tool_data(self):
        original = json.loads(answer(usage=dict(prompt_tokens=23, completion_tokens=41,
            prompt_tokens_details=dict(cached_tokens=9))))
        variants = []
        for kind in ("tool", "content", "choices", "finish", "large"):
            data = json.loads(json.dumps(original))
            message = data["choices"][0]["message"]
            if kind == "tool":
                message["tool_calls"] = [{"function": {"arguments": "private tool data"}}]
            elif kind == "content":
                message["content"] = [{"text": "private malformed content"}]
            elif kind == "choices":
                data["choices"] = []
            elif kind == "finish":
                data["choices"][0]["finish_reason"] = ["private malformed reason"]
            else:
                message["content"] = "x" * (backend.contract.MAX_OUTPUT_CHARS + 1)
            variants.append((kind, json.dumps(data).encode()))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "provider.json"
            path.write_text(json.dumps(dict(endpoint="https://test.invalid/v1", model="m", alias="glm")))
            pool = backend.BackendPool(path)
            for kind, raw in variants:
                async def rejected(*args):
                    return backend.decode_answer(raw)
                with self.subTest(kind=kind), patch.object(backend, "complete", rejected):
                    value = json.loads(pool.run(dict(prompt="public", max_output_tokens=256),
                        Path(directory) / "live.json", 30).stdout)
                    self.assertFalse(value["ok"])
                    self.assertFalse(value["retryable"])
                    self.assertEqual((value.get("usage") or {}).get("total_tokens"), 64)
                    self.assertEqual(value["usage"]["cached_input_tokens"], 9)
                    self.assertNotIn("private", json.dumps(value))
                    self.assertNotIn("tool_calls", value)

    def test_rejected_http_reply_remains_failed_and_charges_provider_usage_once(self):
        from tests.test_kimi_scout import scout, packet
        data = json.loads(answer(usage=dict(prompt_tokens=23, completion_tokens=41)))
        data["choices"][0]["message"]["tool_calls"] = [{"function": {"arguments": "private tool data"}}]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scout.initialize(root)
            config = root / "provider.json"
            config.write_text(json.dumps(dict(endpoint="https://test.invalid/v1", model="m", alias="glm")))
            pool = backend.BackendPool(config)
            scout.enqueue(root, packet())
            job = scout.claim(root, 0, 0, 4096)
            calls = []
            async def rejected(*args):
                calls.append(True)
                return backend.decode_answer(json.dumps(data).encode())
            with patch.object(backend, "complete", rejected):
                receipt = scout.execute(root, job, sys.executable, 30, 4096, pool)
            self.assertEqual(calls, [True])
            self.assertEqual(receipt["state"], "FAILED")
            self.assertIsNone(receipt["result"])
            self.assertEqual(receipt["charge_basis"], "provider_report")
            self.assertEqual(receipt["charged_tokens_or_reservation"], 64)
            self.assertEqual(receipt["token_accounting"]["reported_usage"]["total_tokens"], 64)
            self.assertIsNone(receipt["token_accounting"]["interrupted_usage_observation"])
            self.assertNotIn("private", json.dumps(receipt))

    def test_error_usage_boundary_filters_forged_attributes_and_keeps_unknowns(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "provider.json"
            path.write_text(json.dumps(dict(endpoint="https://test.invalid/v1", model="m", alias="glm")))
            pool = backend.BackendPool(path)
            for incoming, expected in (({}, None),
                (dict(input_tokens="private", output_tokens=2, total_tokens=99), None),
                (dict(input_tokens=0, output_tokens=0, total_tokens="private", extra="private"), 0),
                (dict(input_tokens=7, output_tokens=5, total_tokens=99, extra="private"), 12)):
                error = backend.contract.BackendError("invalid_http_backend_response")
                error._scout_final_usage = incoming
                async def rejected(*args):
                    raise error
                with self.subTest(expected=expected), patch.object(backend, "complete", rejected):
                    value = json.loads(pool.run(dict(prompt="public", max_output_tokens=256),
                        Path(directory) / "live.json", 30).stdout)
                    self.assertEqual((value.get("usage") or {}).get("total_tokens"), expected)
                    self.assertFalse(value["ok"])
                    self.assertNotIn("private", json.dumps(value))

    def test_invalid_responses_and_output_bound(self):
        for raw in (b"null", b"{}", b"not JSON", b'{"choices":[]}',
                    b'{"choices":[{},{}]}', b"x" * (backend.MAX_RESPONSE_BYTES + 1)):
            with self.subTest(raw_length=len(raw)), self.assertRaises(backend.contract.BackendError):
                backend.decode_answer(raw)

    def test_config_requires_explicit_http_and_no_foreign_secrets(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "provider.json"
            valid = dict(endpoint="http://test.invalid/v1/chat/completions", model="example", alias="example")
            path.write_text(json.dumps(valid))
            with self.assertRaises(backend.contract.BackendError):
                backend.load_config(path)
            valid["allow_http"] = True
            path.write_text(json.dumps(valid))
            self.assertEqual(backend.load_config(path), valid)
            for field, value in (("endpoint", "https://user:secret@test.invalid/v1"),
                                 ("endpoint", "https://test.invalid/v1?key=secret"),
                                 ("api_key", "secret\nheader"), ("allow_http", 1),
                                 ("kimi_config", "secret.toml")):
                invalid = {**valid, field: value}
                path.write_text(json.dumps(invalid))
                with self.subTest(field=field), self.assertRaises(backend.contract.BackendError):
                    backend.load_config(path)

    def test_no_kimi_credentials_or_reasoning_in_error(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "provider.json"
            path.write_text(json.dumps(dict(endpoint="https://test.invalid/v1/chat/completions", model="m", alias="glm")))
            pool = backend.BackendPool(path)
            async def denied(*args):
                raise backend.ProviderHTTPError(403)
            with patch.object(backend, "complete", denied):
                result = json.loads(pool.run(dict(prompt="public source", max_output_tokens=256),
                    Path(directory)/"live.json", 30).stdout)
            self.assertFalse(result["ok"])
            self.assertEqual(result["http_status"], 403)
            self.assertEqual(result["error_type"], "PermissionDeniedError")
            self.assertFalse(result["retryable"])
            self.assertEqual(result["model_alias"], "glm")
            self.assertEqual(result["provider_type"], "openai_http")
            self.assertNotIn("kimi_version", result)
            self.assertEqual(pool.process_starts, 0)

    def test_reasoning_effort_is_explicit_controller_configuration_only(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "provider.json"
            base = dict(endpoint="https://test.invalid/v1", model="glm-5.3", alias="glm")
            for effort in ("none", "low", "high", "max"):
                path.write_text(json.dumps({**base, "reasoning_effort": effort}))
                self.assertEqual(backend.load_config(path)["reasoning_effort"], effort)
            for effort in (None, True, 1, "medium", "LOW", {}, []):
                path.write_text(json.dumps({**base, "reasoning_effort": effort}))
                with self.subTest(effort=effort), self.assertRaises(backend.contract.BackendError):
                    backend.load_config(path)

    def test_thinking_mode_requires_an_explicit_finite_controller_setting(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "provider.json"
            base = dict(endpoint="https://test.invalid/v1", model="m", alias="local")
            for mode in ("adaptive", "disabled"):
                path.write_text(json.dumps({**base, "thinking_mode": mode}))
                self.assertEqual(backend.load_config(path)["thinking_mode"], mode)
            for mode in (None, True, 1, "enabled", "none", "DISABLED", {}, []):
                path.write_text(json.dumps({**base, "thinking_mode": mode}))
                with self.subTest(mode=mode), self.assertRaises(backend.contract.BackendError):
                    backend.load_config(path)

    def test_thinking_wire_and_receipts_match_controller_on_success_and_failure(self):
        from tests.test_kimi_scout import scout, packet, result
        from tests.test_scout_comparison_transport import provider_fixture

        for mode, status in ((None, 200), ("adaptive", 200), ("disabled", 200),
                             ("disabled", 503)):
            payload = answer(usage=dict(prompt_tokens=23, completion_tokens=41),
                             configured_thinking_mode="provider-must-not-control-this")
            value = json.loads(payload)
            value["choices"][0]["message"]["content"] = json.dumps(result())
            with self.subTest(mode=mode, status=status), tempfile.TemporaryDirectory() as directory, provider_fixture(
                status=status, payload=json.dumps(value).encode()
            ) as (endpoint, requests):
                root = Path(directory)
                scout.initialize(root)
                path = root / "provider.json"
                config = dict(endpoint=endpoint, model="fixture-model", alias="local",
                              allow_http=True)
                if mode is not None:
                    config["thinking_mode"] = mode
                path.write_text(json.dumps(config))
                pool = backend.BackendPool(path)
                scout.enqueue(root, packet("untrusted thinking_mode=adaptive"))
                job = scout.claim(root, 0, 0, 4096)
                receipt = scout.execute(root, job, sys.executable, 10, 4096, pool)
                self.assertEqual(len(requests), 1)
                sent = json.loads(requests[0][1])
                controls = receipt["backend_request_controls"]
                if mode is None:
                    self.assertNotIn("thinking", sent)
                    self.assertNotIn("configured_thinking_mode", controls)
                else:
                    self.assertEqual(sent["thinking"], {"type": mode})
                    self.assertEqual(controls["configured_thinking_mode"], mode)
                self.assertEqual(receipt["state"], "REVIEW" if status == 200 else "FAILED")
                stored = json.loads((root / "results" / f"{job['id']}.json").read_text())
                self.assertEqual(stored["backend_request_controls"], controls)
                self.assertNotIn("provider-must-not-control-this", json.dumps(stored))
                pool.close()

    def test_http_protocol_is_bounded_closed_and_never_retried(self):
        seen = {}
        class Context:
            async def __aenter__(self):
                return self
            async def __aexit__(self, *args):
                seen["closed"] = seen.get("closed", 0) + 1
        class Response(Context):
            status_code = 200
            async def aiter_bytes(self):
                yield answer()
        class Client(Context):
            def __init__(self, **kwargs):
                seen["client"] = kwargs
            def stream(self, method, endpoint, **kwargs):
                seen.update(method=method, request=kwargs)
                seen["calls"] = seen.get("calls", 0) + 1
                return Response()
        fake = SimpleNamespace(AsyncClient=Client, Timeout=lambda *a, **k: (a, k))
        for effort in (None, "none", "low", "high", "max"):
            seen.clear()
            config = dict(endpoint="https://test.invalid/v1", model="m", alias="m")
            if effort is not None:
                config["reasoning_effort"] = effort
            with patch.dict(sys.modules, {"httpx": fake}):
                result = asyncio.run(backend.complete(dict(prompt="public", max_output_tokens=256,
                    timeout_seconds=2, reasoning_effort="packet-must-not-override-controller"), config))
            if effort is None:
                self.assertNotIn("reasoning_effort", seen["request"]["json"])
            else:
                self.assertEqual(seen["request"]["json"]["reasoning_effort"], effort)
            self.assertEqual(seen["calls"], 1)
        self.assertTrue(result["ok"])
        self.assertFalse(seen["client"]["trust_env"])
        self.assertFalse(seen["client"]["follow_redirects"])
        self.assertEqual(seen["calls"], 1)
        self.assertEqual(seen["closed"], 2)
        self.assertNotIn("Authorization", seen["request"]["headers"])
        self.assertNotIn("tools", seen["request"]["json"])
        self.assertFalse(seen["request"]["json"]["stream"])

    def test_deadline_cancels_and_closes(self):
        closed = []
        class Client:
            async def __aenter__(self):
                return self
            async def __aexit__(self, *args):
                closed.append(True)
            def stream(self, *args, **kwargs):
                return self
            status_code = 200
            async def aiter_bytes(self):
                await asyncio.sleep(10)
                yield b""
        fake = SimpleNamespace(AsyncClient=lambda **k: Client(), Timeout=lambda *a, **k: None)
        with patch.dict(sys.modules, {"httpx": fake}), self.assertRaises(TimeoutError):
            asyncio.run(backend.complete(dict(prompt="public", max_output_tokens=256,
                timeout_seconds=0.01), dict(endpoint="https://test.invalid", model="m", alias="m")))
        self.assertEqual(len(closed), 2)

    def test_loopback_timeout_distinguishes_headers_from_response_body(self):
        import httpx

        for body_started in (False, True):
            with self.subTest(body_started=body_started):
                release, entered = Event(), Event()
                requests, progress = [], []

                class Handler(BaseHTTPRequestHandler):
                    def do_POST(self):
                        self.rfile.read(int(self.headers["Content-Length"]))
                        requests.append(self.path)
                        if body_started:
                            self.send_response(200)
                            self.send_header("Content-Length", "1000")
                            self.end_headers()
                            self.wfile.write(b'{"private_provider_body":')
                            self.wfile.flush()
                        entered.set()
                        release.wait(3)

                    def log_message(self, *args):
                        pass

                server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
                thread = Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    request = dict(prompt="public", max_output_tokens=256, timeout_seconds=0.5)
                    config = dict(endpoint=f"http://127.0.0.1:{server.server_port}/v1/chat/completions",
                                  model="local", alias="local")
                    with self.assertRaises((TimeoutError, httpx.TimeoutException)) as caught:
                        asyncio.run(backend.complete(request, config,
                            lambda text, phase: progress.append((text, phase))))
                    self.assertTrue(entered.is_set())
                    payload = backend.contract.safe_error(caught.exception)
                    expected = "streaming" if body_started else "requesting"
                    self.assertEqual(payload["failure_phase"], expected)
                    self.assertEqual(requests, ["/v1/chat/completions"])
                    self.assertEqual(progress[-1], ("", "failed"))
                    self.assertTrue(all(text == "" for text, _ in progress))
                    self.assertNotIn("usage", payload)
                    self.assertNotIn("private_provider_body", json.dumps(payload))
                finally:
                    release.set()
                    server.shutdown()
                    server.server_close()
                    thread.join(timeout=3)
                    self.assertFalse(thread.is_alive())


if __name__ == "__main__":
    unittest.main()
