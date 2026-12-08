"""Opt-in loopback transport for budget-matched, nonstreaming comparisons.

Forward unchanged request bodies to one controller-configured provider. This is
accounting infrastructure, not an agent, evaluator, sandbox or production route.
Original SDK retries remain visible locally; every upstream attempt is reserved
on disk before dispatch. Unknown usage/outcomes stop further upstream calls.
"""
from __future__ import annotations

import asyncio
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import secrets
import socket
import threading
import time

import scout_openai_backend as backend
from scout_model_usage import messages_usage


class ComparisonNetworkGuard:
    """Optional Python audit hook for a trusted controller, not a sandbox.

    Resolve configured destinations BEFORE installing the hook. Model-generated
    programs still need OS isolation; this cannot restrict child processes or
    native code. Use a disposable process: Python audit hooks cannot be removed.
    Prepare controller IPC first (Windows event loops can create TCP self-pipes);
    do not broaden the allowlist to all loopback ports to accommodate it.
    """

    @staticmethod
    def host(value):
        # httpx/AnyIO may pass ASCII bytes to getaddrinfo; urllib uses str.
        if isinstance(value, bytes):
            value = value.decode("ascii")
        if not isinstance(value, str) or not value or "\0" in value:
            raise ValueError("expected a DNS name or IP literal")
        try:
            return str(ipaddress.ip_address(value))
        except ValueError:
            return value.rstrip(".").encode("idna").decode("ascii").lower()

    def __init__(self, destinations=()):
        self._hosts, self._addresses = set(), set()
        self.stats = {"connections": 0, "denied": 0}
        for host, port in destinations:
            if type(port) is not int or not 1 <= port <= 65535:
                raise ValueError("expected a concrete TCP port")
            normalized = self.host(host)
            self._hosts.add(normalized)
            for item in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
                address = (self.host(item[4][0]), item[4][1])
                self._addresses.add(address)
                self._hosts.add(address[0])

    def allow_loopback(self, address):
        """Register one controller-owned relay/fixture; never a wildcard port."""
        host, port = address[:2]
        normalized = self.host(host)
        if (not ipaddress.ip_address(normalized).is_loopback or type(port) is not int
                or not 1 <= port <= 65535):
            raise ValueError("expected a concrete owned loopback address")
        self._hosts.add(normalized)
        self._addresses.add((normalized, port))

    def discard_loopback(self, address):
        """Revoke a closed owned listener; retain other explicit TCP ports."""
        host, port = address[:2]
        normalized = self.host(host)
        if (not ipaddress.ip_address(normalized).is_loopback or type(port) is not int
                or not 1 <= port <= 65535):
            raise ValueError("expected a concrete owned loopback address")
        self._addresses.discard((normalized, port))

    def __call__(self, event, args):
        allowed = True
        try:
            if event == "socket.getaddrinfo":
                allowed = self.host(args[0]) in self._hosts
            elif event == "socket.connect" and isinstance(args[1], tuple):
                allowed = (self.host(args[1][0]), args[1][1]) in self._addresses
                if allowed:
                    self.stats["connections"] += 1
        except (ValueError, UnicodeError, IndexError, TypeError):
            allowed = False
        if not allowed:
            self.stats["denied"] += 1
            self.stats["last_denied_event"] = event
            raise RuntimeError("Unconfigured controller network destination")


def completion_shape(value, *, request_contract="chat"):
    """Bounded wire diagnostics without response text or a validity verdict.

    Character counts are not token counts or evidence of reasoning quality.
    Unknown finish labels stay redacted. This metadata neither accepts a model
    answer nor changes forwarding, charging, retries or stop conditions.
    """
    if request_contract == "messages":
        blocks = value.get("content") if isinstance(value, dict) else None
        if not isinstance(blocks, list):
            return None
        stop = value.get("stop_reason")
        if stop is not None and (not isinstance(stop, str) or stop not in
                {"end_turn", "tool_use", "max_tokens", "stop_sequence", "refusal", "pause_turn"}):
            stop = "other"
        kinds = [block.get("type") if isinstance(block, dict) else None for block in blocks[:16]]
        return {"stop_reason": stop, "block_count": len(blocks),
                "tool_call_count": kinds.count("tool_use"),
                "text_characters": sum(len(block["text"]) for block in blocks[:16]
                                       if isinstance(block, dict) and block.get("type") == "text"
                                       and isinstance(block.get("text"), str)),
                "complete": len(blocks) <= 16}
    choices = value.get("choices") if isinstance(value, dict) else None
    if not isinstance(choices, list):
        return None
    rows = []
    for choice in choices[:4]:
        if not isinstance(choice, dict):
            rows.append({"choice_kind": "invalid"})
            continue
        finish = choice.get("finish_reason")
        if finish is not None and (not isinstance(finish, str) or finish not in
                {"stop", "length", "tool_calls", "function_call", "content_filter", "error"}):
            finish = "other"
        if request_contract == "token-completions":
            content = choice.get("text")
            rows.append({"finish_reason": finish,
                         "content_kind": ("text" if isinstance(content, str) else
                                          "null" if content is None else "other"),
                         "content_characters": len(content) if isinstance(content, str) else None})
            continue
        message = choice.get("message")
        message = message if isinstance(message, dict) else {}
        content = message.get("content")
        reasoning = message.get("reasoning_content")
        tools = message.get("tool_calls")
        rows.append({"finish_reason": finish,
                     "content_kind": ("text" if isinstance(content, str) else
                                      "list" if isinstance(content, list) else
                                      "null" if content is None else "other"),
                     "content_characters": len(content) if isinstance(content, str) else None,
                     "reasoning_content_characters": len(reasoning) if isinstance(reasoning, str) else None,
                     "tool_call_count": len(tools) if isinstance(tools, list) else None})
    return {"choice_count": len(choices), "choices": rows, "complete": len(choices) <= 4}


def summarize_journal(path):
    """Recompute cost observations, including reserved calls lost to a crash.

    No execution/resume, guesses about billing, or zero-filling of a missing
    response. Reject malformed/truncated journals rather than silently dropping
    their tail. A valid reserved prefix without a result is explicitly unknown.
    """
    attempts = {}
    opened = False
    closed = None
    with Path(path).open(encoding="utf-8") as stream:
        for index, line in enumerate(stream):
            try:
                if not line.endswith("\n"):
                    raise ValueError
                row = json.loads(line)
                event = row["event"]
                if not isinstance(row, dict) or closed is not None:
                    raise ValueError
                if index == 0:
                    if event != "opened":
                        raise ValueError
                    opened = True
                elif event == "dispatch_reserved":
                    attempt = row["attempt"]
                    if type(attempt) is not int or attempt != len(attempts) + 1:
                        raise ValueError
                    attempts[attempt] = {"terminal": False, "usage": None}
                elif event in ("upstream_returned", "upstream_unknown"):
                    attempt = row["attempt"]
                    if type(attempt) is not int or attempt not in attempts or attempts[attempt]["terminal"]:
                        raise ValueError
                    usage = row.get("usage")
                    if event == "upstream_unknown" and usage is not None:
                        raise ValueError
                    if event == "upstream_returned" and usage is not None:
                        values = [usage[k] for k in ("input_tokens", "output_tokens", "total_tokens")]
                        if any(type(v) is not int or v < 0 for v in values) or values[0] + values[1] != values[2]:
                            raise ValueError
                    attempts[attempt] = {"terminal": True, "usage": usage}
                elif event == "closed":
                    closed = row
                elif event != "local_denied":
                    raise ValueError
            except (ValueError, KeyError, TypeError):
                raise ValueError("incomplete or invalid comparison journal") from None
    if not opened:
        raise ValueError("empty comparison journal")
    result = dict(upstream_attempts=len(attempts),
                  known_reported_tokens=sum(x["usage"]["total_tokens"] for x in attempts.values() if x["usage"] is not None),
                  unknown_usage_attempts=sum(x["usage"] is None for x in attempts.values()),
                  pending_attempts=sum(not x["terminal"] for x in attempts.values()),
                  journal_closed=closed is not None,
                  local_requests=closed.get("local_requests") if closed else None)
    if closed and any(closed.get(k) != result[k] for k in
                      ("upstream_attempts", "known_reported_tokens", "unknown_usage_attempts")):
        raise ValueError("closed comparison accounting disagrees with durable events")
    return result


def diagnose_single_request_journal(path):
    """Attribute a settled request's transport outcome, never model validity.

    A loopback HTTP error can follow an upstream 200 whose paid response was
    withheld by the local usage gate. Multiple requests stay unattributed.
    This opt-in read neither changes accounting nor authorizes a retry.
    """
    path = Path(path)
    with path.open("rb") as stream:
        raw = stream.read(1_000_001)
    if len(raw) > 1_000_000:
        raise ValueError("comparison diagnostic exceeds read bound")
    accounting = summarize_journal(path)
    with path.open("rb") as stream:
        if stream.read(1_000_001) != raw:
            raise ValueError("comparison journal changed during diagnosis")
    rows = [json.loads(line) for line in raw.decode("utf-8").splitlines()]
    result = dict(classification="INCOMPLETE_OR_UNKNOWN_OUTCOME",
                  accounting=accounting, model_output_validity="NOT_ASSESSED",
                  journal_sha256=hashlib.sha256(raw).hexdigest())
    if not accounting["journal_closed"] or accounting["pending_attempts"]:
        return result
    if not accounting["upstream_attempts"]:
        result["classification"] = "NO_UPSTREAM_DISPATCH"
        return result
    if accounting["upstream_attempts"] != 1 or accounting["local_requests"] != 1:
        result["classification"] = "MULTI_REQUEST_JOURNAL_UNATTRIBUTED"
        return result
    returned = [(i, row) for i, row in enumerate(rows)
                if row["event"] == "upstream_returned"]
    if len(returned) != 1:
        return result
    index, response = returned[0]
    status = response.get("status")
    if type(status) is not int or not 100 <= status <= 599:
        return result
    result["upstream_http_status"] = status
    if status != 200:
        result["classification"] = "UPSTREAM_HTTP_FAILURE"
        return result
    denied = [(i, row) for i, row in enumerate(rows)
              if row["event"] == "local_denied"]
    if accounting["unknown_usage_attempts"]:
        result["classification"] = "UPSTREAM_SUCCESS_USAGE_UNKNOWN"
    elif not denied:
        result["classification"] = "UPSTREAM_SUCCESS_NO_LOCAL_DENIAL"
    else:
        result["classification"] = "LOCAL_DENIAL_UNATTRIBUTED"
        limits = rows[0].get("limits")
        limit = limits.get("reported_token_stop") if isinstance(limits, dict) else None
        if (len(denied) == 1 and denied[0][0] > index
                and denied[0][1].get("reason") == "reported_token_stop"
                and response.get("stop_reason") == "reported_token_stop"
                and rows[-1].get("stop_reason") == "reported_token_stop"
                and type(limit) is int and limit > 0
                and accounting["known_reported_tokens"] > limit):
            result["classification"] = "LOCAL_POST_USAGE_BUDGET_REJECTION"
    return result


class ComparisonTransport:
    """One process/arm, one fresh journal, one shared request/wall/token stop.

    Reported tokens are a post-response stop, not a hard billing quota: input
    usage is unknown before response and a final request may overshoot. Cached
    and reasoning counters are subsets for OpenAI responses. The explicit native
    Messages contract instead includes its documented disjoint cache counters.
    No resume or automatic retry is offered.

    Strict response cardinality remains the default. The explicit single-sample
    Chat "sdk" mode forwards the original response bytes for the caller's own
    parser, including malformed/extra choices; it never picks or merges one.
    Reported usage, unknown-outcome and budget stops are unchanged. This is an
    interface policy for separately reviewed ordinary-agent comparisons, not a
    fallback or permission to reinterpret earlier strict-mode outcomes.
    """

    def __init__(self, config_file, journal, *, max_requests, reported_token_stop,
                 wall_seconds, request_seconds, max_output_tokens,
                 max_request_bytes=262144, max_samples=1, request_contract="chat",
                 response_cardinality="strict"):
        if request_contract not in ("chat", "token-completions", "messages"):
            raise ValueError("invalid request_contract")
        if response_cardinality not in ("strict", "sdk"):
            raise ValueError("invalid response_cardinality")
        if response_cardinality == "sdk" and (request_contract != "chat" or max_samples != 1):
            raise ValueError("SDK response handling requires single-sample Chat requests")
        self.response_cardinality = response_cardinality
        if request_contract == "messages" and max_samples != 1:
            raise ValueError("Messages contract has no multi-sample request")
        self.request_contract = request_contract
        self.config = backend.load_config(config_file)
        if "api_format" in self.config:
            raise ValueError("comparison transport cannot silently apply api_format")
        if "reasoning_effort" in self.config:
            raise ValueError("comparison transport cannot silently apply reasoning_effort")
        if "thinking_mode" in self.config:
            raise ValueError("comparison transport cannot silently apply thinking_mode")
        for name, value in (("max_requests", max_requests),
                            ("reported_token_stop", reported_token_stop),
                            ("max_output_tokens", max_output_tokens),
                            ("max_request_bytes", max_request_bytes),
                            ("max_samples", max_samples)):
            if type(value) is not int or value <= 0:
                raise ValueError("invalid " + name)
        for value in (wall_seconds, request_seconds):
            if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
                raise ValueError("invalid wall/request seconds")
        # Admit the real optional HTTP dependency before creating the journal.
        backend.import_module("httpx")
        self.limits = dict(max_requests=max_requests, reported_token_stop=reported_token_stop,
                           wall_seconds=wall_seconds, request_seconds=request_seconds,
                           max_output_tokens=max_output_tokens,
                           max_request_bytes=max_request_bytes, max_samples=max_samples)
        self._file = Path(journal).open("x", encoding="utf-8")
        self._lock = threading.Lock()
        self._started = time.monotonic()
        self._attempts = self._tokens = self._unknown = self._local_requests = 0
        self._stop = None
        self._server = self._thread = None
        self.api_key = secrets.token_urlsafe(32)
        try:
            extra = ({"request_contract": request_contract}
                     if request_contract != "chat" else {})
            if response_cardinality != "strict":
                extra["response_cardinality"] = response_cardinality
            self._record("opened", limits=self.limits, model_alias=self.config["alias"], **extra)
        except BaseException:
            self._file.close()
            raise

    def _record(self, event, **fields):
        self._file.write(json.dumps(dict(event=event, at=time.time(), **fields)) + "\n")
        self._file.flush()
        os.fsync(self._file.fileno())

    def _record_or_stop(self, event, **fields):
        # A failed write/fsync may already have left bytes on disk. Never
        # append a competing terminal record or pretend the journal closed.
        if self._stop == "journal_write_failed":
            return False
        try:
            self._record(event, **fields)
        except OSError:
            self._stop = "journal_write_failed"
            return False
        return True

    @property
    def base_url(self):
        if self._server is None:
            raise RuntimeError("transport not started")
        return f"http://127.0.0.1:{self._server.server_port}/v1"

    def summary(self):
        with self._lock:
            return dict(upstream_attempts=self._attempts, local_requests=self._local_requests,
                        known_reported_tokens=self._tokens, unknown_usage_attempts=self._unknown,
                        stop_reason=self._stop)

    def _deny(self, reason):
        if not self._record_or_stop("local_denied", reason=reason):
            reason = self._stop
        # A synthetic, explicitly labelled nonretryable guard response. Preserve
        # the actual provider outcome separately; never call this a provider400.
        return 400, "application/json", json.dumps(dict(error=dict(
            type="comparison_controller_stop", message=reason))).encode()

    async def _forward(self, raw, timeout, *, messages_version=None):
        import httpx

        headers = {"Content-Type": "application/json"}
        if self.config.get("api_key"):
            if self.request_contract == "messages":
                headers["x-api-key"] = self.config["api_key"]
            else:
                headers["Authorization"] = "Bearer " + self.config["api_key"]
        if messages_version is not None:
            headers["anthropic-version"] = messages_version
        async with asyncio.timeout(timeout):
            async with httpx.AsyncClient(timeout=timeout, trust_env=False,
                                         follow_redirects=False) as client:
                async with client.stream("POST", self.config["endpoint"], content=raw,
                                         headers=headers) as response:
                    content = bytearray()
                    async for chunk in response.aiter_bytes():
                        content.extend(chunk)
                        if len(content) > backend.MAX_RESPONSE_BYTES:
                            raise ValueError("response exceeds common byte limit")
                    return response.status_code, response.headers.get(
                        "Content-Type", "application/octet-stream"), bytes(content)

    def _dispatch(self, path, raw, *, messages_version=None):
        with self._lock:
            if self._stop:
                return self._deny(self._stop)
            remaining = self.limits["wall_seconds"] - (time.monotonic() - self._started)
            if remaining <= 0:
                self._stop = "wall_limit"
            elif self._attempts >= self.limits["max_requests"]:
                self._stop = "request_limit"
            elif self._tokens >= self.limits["reported_token_stop"]:
                self._stop = "reported_token_stop"
            if self._stop:
                return self._deny(self._stop)
            try:
                body = json.loads(raw)
                expected = ({"/v1/messages", "/anthropic/v1/messages"}
                            if self.request_contract == "messages" else
                            {"/v1/completions"} if self.request_contract == "token-completions"
                            else {"/v1/chat/completions"})
                if path not in expected or not isinstance(body, dict):
                    raise ValueError
                if self.request_contract == "token-completions":
                    prompt = body.get("prompt")
                    valid_input = (isinstance(prompt, list) and bool(prompt)
                                   and all(type(token) is int and token >= 0 for token in prompt)
                                   and not any(field in body for field in
                                               ("messages", "tools", "tool_choice", "functions", "function_call", "best_of")))
                else:
                    valid_input = isinstance(body.get("messages"), list)
                    if self.request_contract == "messages":
                        valid_input = valid_input and bool(body["messages"]) and not any(
                            field in body for field in ("n", "prompt", "best_of"))
                # Some Chat SDKs emit max_completion_tokens instead. Forward
                # the original bytes, but admit exactly one explicit limit;
                # accepting both would let provider precedence evade our cap.
                token_fields = {name for name in ("max_tokens", "max_completion_tokens") if name in body}
                if (len(token_fields) != 1 or self.request_contract != "chat"
                        and token_fields != {"max_tokens"}):
                    raise ValueError
                tokens = body[next(iter(token_fields))]
                samples = body.get("n", 1)
                if (body.get("model") != self.config["model"] or body.get("stream", False) is not False
                        or type(tokens) is not int or not 0 < tokens <= self.limits["max_output_tokens"]
                        or type(samples) is not int or not 0 < samples <= self.limits["max_samples"]
                        or not valid_input):
                    raise ValueError
            except (ValueError, TypeError):
                return self._deny("request_outside_common_contract")
            attempt = self._attempts + 1
            began = time.monotonic()
            # Conservative journal reservation: crash or disconnect after this
            # line is an unknown charged attempt, never a free retry.
            self._stop = "upstream_outcome_unknown"
            if not self._record_or_stop("dispatch_reserved", attempt=attempt,
                                        request_sha256=hashlib.sha256(raw).hexdigest(),
                                        request_bytes=len(raw), max_tokens=tokens, samples=samples,
                                        samples_explicit="n" in body,
                                        output_limit_field=next(iter(token_fields))):
                return self._deny(self._stop)
            self._attempts = attempt
            try:
                forward_options = ({"messages_version": messages_version}
                                   if self.request_contract == "messages" else {})
                status, content_type, content = asyncio.run(self._forward(
                    raw, min(remaining, self.limits["request_seconds"]), **forward_options))
                try:
                    value = json.loads(content)
                except (ValueError, UnicodeError):
                    value = None
                if self.request_contract == "messages":
                    try:
                        counts = messages_usage(value.get("usage") if isinstance(value, dict) else None)
                        usage = (None if counts["total_tokens"] is None else dict(
                            input_tokens=counts["total_input_tokens"],
                            output_tokens=counts["output_tokens"], total_tokens=counts["total_tokens"],
                            uncached_input_tokens=counts["input_tokens"],
                            cached_input_tokens=counts["cache_read_input_tokens"],
                            cache_creation_input_tokens=counts["cache_creation_input_tokens"],
                            accounting="messages_disjoint_cache"))
                    except ValueError:
                        usage = None
                else:
                    usage = backend.reported_usage(value.get("usage")) if isinstance(value, dict) else None
                shape = completion_shape(value, request_contract=self.request_contract)
            except Exception as error:
                self._unknown += 1
                self._stop = "upstream_outcome_unknown"
                self._record_or_stop("upstream_unknown", attempt=attempt, error_type=type(error).__name__,
                                     elapsed_seconds=time.monotonic()-began)
                return self._deny(self._stop)
            if usage is None:
                self._unknown += 1
            else:
                self._tokens += usage["total_tokens"]
            self._stop = ("upstream_http_error" if status != 200 else
                          "usage_unknown" if usage is None else
                          "upstream_choice_count_mismatch" if self.request_contract != "messages"
                          and self.response_cardinality == "strict"
                          and shape.get("choice_count") != samples else
                          "reported_token_stop" if self._tokens >= self.limits["reported_token_stop"]
                          else None)
            if not self._record_or_stop(
                "upstream_returned", attempt=attempt, status=status,
                response_bytes=len(content), response_sha256=hashlib.sha256(content).hexdigest(),
                usage=usage, completion_shape=shape,
                elapsed_seconds=time.monotonic()-began, stop_reason=self._stop,
            ):
                return self._deny(self._stop)
            # Charge the observation but withhold an otherwise successful
            # completion when its accounting is unknown or over budget.
            if status == 200 and (usage is None or self._tokens > self.limits["reported_token_stop"]
                                  or self._stop == "upstream_choice_count_mismatch"):
                return self._deny(self._stop)
            return status, content_type, content

    def __enter__(self):
        if self._server is not None:
            raise RuntimeError("transport already started")
        owner = self

        class Server(ThreadingHTTPServer):
            daemon_threads = False

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                with owner._lock:
                    owner._local_requests += 1
                # Bound incomplete/malformed local requests too, without
                # inheriting callers' credentials or following their URLs.
                self.connection.settimeout(min(3, owner.limits["request_seconds"]))
                try:
                    length = self.headers.get("Content-Length", "")
                    if not length.isdigit() or not 0 < int(length) <= owner.limits["max_request_bytes"]:
                        raise ValueError
                    raw = self.rfile.read(int(length))
                    if len(raw) != int(length):
                        raise ValueError
                except (OSError, ValueError):
                    self.send_error(400, "comparison request body rejected")
                    return
                # Drain the bounded normal body before rejecting credentials;
                # closing with unread POST bytes can reset Windows clients
                # before they receive the otherwise valid401 response.
                if owner.request_contract == "messages":
                    authenticated = secrets.compare_digest(
                        self.headers.get("x-api-key", ""), owner.api_key)
                else:
                    authenticated = secrets.compare_digest(
                        self.headers.get("Authorization", ""), "Bearer " + owner.api_key)
                if not authenticated:
                    self.send_error(401, "comparison transport authentication required")
                    return
                options = {}
                if owner.request_contract == "messages":
                    version = self.headers.get("anthropic-version")
                    if (self.headers.get("anthropic-beta") is not None
                            or (version is not None and re.fullmatch(
                                r"[0-9]{4}-[0-9]{2}-[0-9]{2}", version) is None)):
                        self.send_error(400, "unsupported Messages headers")
                        return
                    options["messages_version"] = version
                status, content_type, content = owner._dispatch(self.path, raw, **options)
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Content-Length", str(len(content)))
                    self.end_headers()
                    self.wfile.write(content)
                except OSError:
                    # The provider observation is already durable. A caller
                    # disconnect must not undo its request or token charge.
                    pass

        try:
            self._server = Server(("127.0.0.1", 0), Handler)
        except BaseException:
            self._file.close()
            raise
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *_):
        try:
            if self._server is not None:
                self._server.shutdown()
                self._server.server_close()  # Wait for bounded owned handlers.
                self._thread.join()
            if self._stop != "journal_write_failed":
                self._record("closed", **self.summary())
        finally:
            self._file.close()
