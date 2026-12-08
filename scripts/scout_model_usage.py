"""Offline provider usage normalization and model-attempt accounting.

Use messages_usage only for documented disjoint cache counters. OpenAI-style
prompt_tokens already includes cache reads: do not apply that sum to it.
Counts are observations, not dollars, comparable compute, or quality scores.
Responses input already includes cached input; use responses_usage explicitly
for that family, never the disjoint Messages sum.
"""

import hashlib
import json
import math
import re

COUNTERS = (
    "input_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
    "output_tokens",
)


def messages_usage(usage):
    """Keep absent counters unknown; a returned zero is different from absence.

    MiniMax documents this composition at:
    https://platform.minimax.io/docs/api-reference/anthropic-api-compatible-cache
    Retain the original response alongside this derived view. This helper does
    not authenticate usage or reconstruct usage from a CLI's model text.
    """
    if usage is not None and not isinstance(usage, dict):
        raise ValueError("usage must be an object or null")
    usage = usage or {}
    if any(key in usage for key in ("prompt_tokens", "completion_tokens")):
        raise ValueError("inclusive prompt-token accounting is not Messages accounting")
    counts = {}
    for name in COUNTERS:
        value = usage.get(name)
        if value is not None and (type(value) is not int or value < 0):
            raise ValueError(f"{name} must be a nonnegative integer or null")
        counts[name] = value
    input_counts = [counts[name] for name in COUNTERS[:3]]
    total_input = None if None in input_counts else sum(input_counts)
    output = counts["output_tokens"]
    return {
        **counts,
        "total_input_tokens": total_input,
        "total_tokens": (
            None if total_input is None or output is None else total_input + output
        ),
        "missing_counters": [name for name in COUNTERS if counts[name] is None],
    }


def responses_usage(usage):
    """Offline view of inclusive Responses counters, not stream finality.

    The caller must select the actual protocol family and establish that the
    response is final. A numeric usage object alone proves neither. Missing
    cache/reasoning subsets do not erase known inclusive input/output totals.
    Preserve the original usage, including provider-specific prices, separately.
    """
    if usage is not None and not isinstance(usage, dict):
        raise ValueError("usage must be an object or null")
    usage = usage or {}
    incompatible = (
        "prompt_tokens", "completion_tokens",
        "cache_creation_input_tokens", "cache_read_input_tokens",
    )
    if any(name in usage for name in incompatible):
        raise ValueError("expected Responses inclusive accounting")

    def count(value):
        if value is not None and (type(value) is not int or value < 0):
            raise ValueError("counter must be a nonnegative integer or null")
        return value

    incoming = count(usage.get("input_tokens"))
    outgoing = count(usage.get("output_tokens"))
    reported = count(usage.get("total_tokens"))
    total = None if incoming is None or outgoing is None else incoming + outgoing
    if total is not None and reported is not None and total != reported:
        raise ValueError("inconsistent Responses total")
    subsets = []
    for field, name, parent in (
        ("input_tokens_details", "cached_tokens", incoming),
        ("output_tokens_details", "reasoning_tokens", outgoing),
    ):
        details = usage.get(field)
        if details is not None and not isinstance(details, dict):
            raise ValueError("token details must be an object or null")
        value = count((details or {}).get(name))
        if value is not None and parent is not None and value > parent:
            raise ValueError("token subset exceeds its inclusive counter")
        subsets.append(value)
    return {
        "input_tokens": incoming,
        "output_tokens": outgoing,
        "total_tokens": total,
        "reported_total_tokens": reported,
        "cached_input_tokens": subsets[0],
        "reasoning_output_tokens": subsets[1],
        "missing_counters": [name for name in ("input_tokens", "output_tokens")
                             if usage.get(name) is None],
    }


def summarize_token_attempts(attempts):
    """Offline per-arm accounting of independently identified model attempts.

    The caller supplies a provider-normalized inclusive total and explicitly
    distinguishes final usage from an interrupted stream's last observation.
    Include failed/invalid-answer attempts, not only accepted reviews. Selection
    calls belong to their selected arm; shared acquisition/setup is separate.
    This neither runs calls nor matches budgets, estimates prices or ranks arms.
    """
    if not isinstance(attempts, list) or len(attempts) > 4096:
        raise ValueError("expected at most 4096 attempt records")
    arms, seen = {}, set()
    fields = {"attempt_id", "arm", "total_tokens", "usage_final", "elapsed_seconds"}
    for attempt in attempts:
        if not isinstance(attempt, dict) or set(attempt) != fields:
            raise ValueError("invalid attempt fields")
        for name in ("attempt_id", "arm"):
            if (
                not isinstance(attempt[name], str)
                or re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", attempt[name]) is None
            ):
                raise ValueError(f"invalid {name}")
        identity = attempt["attempt_id"]
        if identity in seen:
            raise ValueError("duplicate attempt_id; do not count shared calls twice")
        seen.add(identity)
        tokens, final = attempt["total_tokens"], attempt["usage_final"]
        elapsed = attempt["elapsed_seconds"]
        if tokens is not None and (type(tokens) is not int or tokens < 0):
            raise ValueError("total_tokens must be a nonnegative integer or null")
        if type(final) is not bool or (final and tokens is None):
            raise ValueError("final usage requires observed total_tokens")
        if elapsed is not None and (
            type(elapsed) not in (int, float)
            or elapsed > 1_000_000_000
            or not math.isfinite(elapsed)
            or elapsed < 0
        ):
            raise ValueError("elapsed_seconds must be within 0..1e9 or null")
        arm = arms.setdefault(
            attempt["arm"],
            {
                "attempts": 0,
                "final_usage_attempts": 0,
                "partial_usage_attempts": 0,
                "missing_usage_attempts": 0,
                "observed_token_sum": 0,
                "final_token_total": None,
                "observed_call_seconds_sum": 0.0,
                "missing_elapsed_attempts": 0,
                "call_seconds_total": None,
            },
        )
        arm["attempts"] += 1
        if tokens is None:
            arm["missing_usage_attempts"] += 1
        else:
            arm["observed_token_sum"] += tokens
            arm["final_usage_attempts" if final else "partial_usage_attempts"] += 1
        if elapsed is None:
            arm["missing_elapsed_attempts"] += 1
        else:
            arm["observed_call_seconds_sum"] += elapsed
    for arm in arms.values():
        if arm["final_usage_attempts"] == arm["attempts"]:
            arm["final_token_total"] = arm["observed_token_sum"]
        if not arm["missing_elapsed_attempts"]:
            arm["call_seconds_total"] = arm["observed_call_seconds_sum"]
    return arms


def summarize_prepared_messages(requests, *, ensure_ascii=True):
    """Audit saved message JSON sizes without returning or modifying their text.

    Each item is an already prepared messages list, not an HTTP request, prompt
    template or token estimate. Encoding uses stdlib json.dumps default spacing
    and the caller's explicit ASCII choice, with non-finite values forbidden.
    Compare against the actual SDK's recorded byte count before transferring
    these observations. Other encoders, request fields and wire framing differ.

    Repeated bytes count repeated *identical serialized message occurrences*;
    they are not provider cache hits, waste, billable tokens or removable cost.
    Keep raw bounded records privately for independent checks. No model call,
    history compression, routing decision or quality judgment is performed.
    """
    if type(ensure_ascii) is not bool:
        raise ValueError("ensure_ascii must be a boolean")
    if not isinstance(requests, list) or len(requests) > 128:
        raise ValueError("expected at most 128 prepared message lists")
    profiles, seen = [], set()
    total_bytes = repeated_bytes = 0
    roles = {"system", "developer", "user", "assistant", "tool", "function"}
    for messages in requests:
        if not isinstance(messages, list) or len(messages) > 4096:
            raise ValueError("expected at most 4096 messages per request")
        by_role, message_bytes = {}, 0
        repeated = 0
        for message in messages:
            if (not isinstance(message, dict) or not isinstance(message.get("role"), str)
                    or message["role"] not in roles):
                raise ValueError("invalid prepared message role")
            raw = json.dumps(message, ensure_ascii=ensure_ascii, allow_nan=False).encode()
            message_bytes += len(raw)
            if message_bytes > 4 * 1024**2:
                raise ValueError("prepared messages exceed 4 MiB")
            role = by_role.setdefault(message["role"], {"messages": 0, "json_bytes": 0})
            role["messages"] += 1
            role["json_bytes"] += len(raw)
            identity = hashlib.sha256(raw).digest()
            if identity in seen:
                repeated += len(raw)
            seen.add(identity)
        # Default JSON spacing adds two array brackets and ', ' between entries.
        envelope = 2 + max(0, len(messages) - 1) * 2
        size = message_bytes + envelope
        total_bytes += size
        repeated_bytes += repeated
        if size > 4 * 1024**2 or total_bytes > 64 * 1024**2:
            raise ValueError("prepared message byte budget exceeded")
        profiles.append({
            "messages": len(messages), "json_bytes": size,
            "by_role": by_role, "envelope_bytes": envelope,
            "repeated_message_bytes": repeated,
        })
    return {
        "requests": profiles, "request_json_bytes_sum": total_bytes,
        "repeated_message_bytes": repeated_bytes,
        "ensure_ascii": ensure_ascii,
        "boundary": "Serialized saved-message bytes only; not tokens, cache hits, "
                    "prices, waste, removable cost or discovery/quality evidence.",
    }
