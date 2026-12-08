"""Bounded source excerpts by exact line or unique literal, without execution.

Language-neutral text location, not a parser, definition resolver or quality
judgment. A match can be in a comment/string; callers must inspect its meaning.
"""

import hashlib
import re


def _numbered_source(source):
    """Validate display labels once; retain every payload character verbatim."""
    if not isinstance(source, dict):
        return None
    text = source.get("text")
    if (not isinstance(text, str) or len(text) > 1_000_000
            or "\r" in text):
        return None
    first, last, total = (source.get(k) for k in ("start_line", "end_line", "total_lines"))
    if (any(type(n) is not int for n in (first, last, total))
            or not 1 <= first <= last <= total):
        return None
    lines = text.split("\n")
    if len(lines) != last - first + 1:
        return None
    payloads = []
    for offset, line in enumerate(lines):
        match = re.fullmatch(r"([1-9][0-9]{0,8}): (.*)", line)
        if match is None or int(match[1]) != first + offset:
            return None
        payloads.append(match[2])
    return text, lines, payloads, first


def _quote_span(numbered, quote):
    """One exact rendered/code match, never whitespace or indentation repair."""
    if (not isinstance(quote, str) or not 1 <= len(quote) <= 300
            or any(c in quote for c in "\r\0") or quote.startswith("\n") or quote.endswith("\n")):
        return None
    text, lines, payloads, first = numbered
    start = text.find(quote)
    if start >= 0:
        if text.find(quote, start + 1) >= 0:
            return None
        return text.count("\n", 0, start), text.count("\n", 0, start + len(quote) - 1), start + len(quote)
    if "\n" not in quote:
        return None
    code = "\n".join(payloads)
    start = code.find(quote)
    if start < 0 or code.find(quote, start + 1) >= 0:
        return None
    left = code.count("\n", 0, start)
    end = start + len(quote)
    right = code.count("\n", 0, end - 1)
    end_column = end - (code.rfind("\n", 0, end) + 1)
    rendered_end = sum(len(line) + 1 for line in lines[:right]) + len(str(first + right)) + 2 + end_column
    return left, right, rendered_end


def source_quote_present(source, quote):
    """Packing eligibility for exact contiguous code under checked line labels.

    Only the renderer's numeric prefixes are removed for a multiline lookup.
    This is not semantic, citation, source-identity or reachability validation.
    """
    numbered = _numbered_source(source)
    return numbered is not None and _quote_span(numbered, quote) is not None


def numbered_source_prefix(source, target_chars):
    """Keep complete display lines, with the first line as the minimum prefix."""
    if type(target_chars) is not int or target_chars < 1:
        return None
    numbered = _numbered_source(source)
    if numbered is None:
        return None
    _, lines, _, first = numbered
    kept, used = [], 0
    for line in lines:
        needed = len(line) + bool(kept)
        if kept and used + needed > target_chars:
            break
        kept.append(line)
        used += needed
    return dict(text="\n".join(kept), start_line=first, end_line=first + len(kept) - 1)


def cited_source_excerpt(source, max_chars, quotes, *, prefer_prefix=True):
    """Retain one unique prior quote in a contiguous *current* numbered window.

    A multiline quote may omit only checked display line labels. Never append
    old evidence, stitch lines, repair code or inflate the caller's budget.
    Unknown line metadata retains ordinary prefix packing.
    `prefer_prefix=False` explicitly compacts an already verified history region
    even when its citation is near the beginning; fresh packing keeps its default.
    """
    if (type(max_chars) is not int or max_chars < 1 or type(prefer_prefix) is not bool
            or not isinstance(quotes, (tuple, list)) or len(quotes) > 5):
        return None
    numbered = _numbered_source(source)
    if numbered is None or len(numbered[0]) <= max_chars:
        return None
    text, lines, _, first = numbered
    for quote in quotes:
        span = _quote_span(numbered, quote)
        if span is None:
            continue
        left, right, rendered_end = span
        # Preserve the old prefix choice when it already carries the first
        # usable citation; this helper does not promise to preserve all quotes.
        if prefer_prefix and rendered_end <= max_chars:
            return None
        size = sum(len(line) for line in lines[left:right + 1]) + right - left
        if size > max_chars:
            continue
        while True:
            grew = False
            if left > 0 and size + 1 + len(lines[left - 1]) <= max_chars:
                left -= 1
                size += 1 + len(lines[left])
                grew = True
            if right + 1 < len(lines) and size + 1 + len(lines[right + 1]) <= max_chars:
                right += 1
                size += 1 + len(lines[right])
                grew = True
            if not grew:
                break
        return dict(text="\n".join(lines[left:right + 1]),
                    start_line=first + left, end_line=first + right)
    return None


def trailing_definition_fragment(source, sources):
    """Select the tail of two contiguous partial definition reads, or abstain.

    This is a packing hint for already supplied numbered source, not a source,
    declaration or completeness proof. Never bridge gaps or combine revisions.
    """
    if not isinstance(source, dict) or not isinstance(sources, (list, tuple)):
        return None
    definition = source.get('requested_definition')
    url = source.get('url')
    if (not isinstance(definition, dict)
            or not isinstance(definition.get('name'), str)
            or any(type(definition.get(k)) is not int for k in ('start_line', 'end_line'))
            or not 1 <= definition['start_line'] <= definition['end_line']
            or not isinstance(url, str)
            or re.fullmatch(r'https://raw\.githubusercontent\.com/[^/]+/[^/]+/[0-9a-f]{40}/[^?#]+\.py', url) is None):
        return None
    parts = [s for s in sources if isinstance(s, dict) and s.get('url') == url
             and s.get('requested_definition') == definition
             and s.get('requested_definition_complete') is False]
    if len(parts) != 2 or not any(s is source for s in parts):
        return None
    if any(_numbered_source(s) is None for s in parts):
        return None
    first, tail = sorted(parts, key=lambda s: s['start_line'])
    if (first['start_line'] != definition['start_line']
            or first['end_line'] + 1 != tail['start_line']
            or not tail['end_line'] <= definition['end_line'] <= first['total_lines']
            or first['total_lines'] != tail['total_lines']):
        return None
    return tail


def _physical_lines(text):
    # Only conventional source newlines, not Unicode separators in literals.
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if lines[-1] == "":
        lines.pop()
    return lines


def source_window(text, *, start_line=None, anchor=None, max_lines=80, max_chars=10000):
    """Select one window; never guess, wrap EOF, repair or silently fall back.

    Anchors are single-line literal substrings, at most 512 characters, occurring
    exactly once in the complete source. Repeated substrings on one line are
    also ambiguous. Returns source digest and one-based bounds only on success.
    """
    if (
        type(max_lines) is not int
        or not 1 <= max_lines <= 80
        or type(max_chars) is not int
        or not 1 <= max_chars <= 10000
    ):
        raise ValueError("invalid excerpt budget")

    def fail(reason):
        return {"status": "FAILED", "error_kind": reason}

    if not isinstance(text, str) or len(text) > 1_000_000:
        return fail("INVALID_SOURCE")
    try:
        raw = text.encode("utf-8")
    except UnicodeEncodeError:
        return fail("INVALID_SOURCE")
    if len(raw) > 1_000_000:
        return fail("SOURCE_LIMIT_EXCEEDED")
    if (start_line is None) == (anchor is None):
        return fail("EXACTLY_ONE_SELECTOR_REQUIRED")
    if anchor is not None:
        if (
            not isinstance(anchor, str)
            or not anchor.strip()
            or len(anchor) > 512
            or any(c in anchor for c in "\r\n\x00")
        ):
            return fail("INVALID_LITERAL_ANCHOR")
        offset = text.find(anchor)
        if offset < 0:
            return fail("ANCHOR_NOT_FOUND")
        if text.find(anchor, offset + 1) >= 0:
            return fail("AMBIGUOUS_ANCHOR")
        # Match splitlines' CRLF/LF/CR handling without changing source bytes.
        prefix = text[:offset].replace("\r\n", "\n").replace("\r", "\n")
        start_line = prefix.count("\n") + 1
    elif type(start_line) is not int or start_line < 1:
        return fail("INVALID_START_LINE")
    lines = _physical_lines(text)
    if start_line > len(lines):
        return fail("WINDOW_BEYOND_SOURCE")
    selected = []
    used = 0
    for line in lines[start_line - 1 : start_line - 1 + max_lines]:
        needed = len(line) + (1 if selected else 0)
        if used + needed > max_chars:
            break
        selected.append(line)
        used += needed
    if not selected:
        return fail("FIRST_LINE_EXCEEDS_CHAR_BUDGET")
    end_line = start_line + len(selected) - 1
    return {
        "status": "ACQUIRED",
        "source_sha256": hashlib.sha256(raw).hexdigest(),
        "selector": "literal" if anchor is not None else "line",
        "start_line": start_line,
        "end_line": end_line,
        "truncated": end_line < len(lines),
        "text": "\n".join(selected),
    }


def source_pair_window(before, after, *, before_start, after_start, line_count, max_chars=4500):
    """Compare two declared revision windows under one delivery ceiling.

    For a known before/after calibration, equal text cannot show a source
    change. Different text still needs independent relevance review. This
    neither finds a better range nor authenticates the input revisions.
    """
    if (type(line_count) is not int or not 1 <= line_count <= 40
            or type(max_chars) is not int or not 1 <= max_chars <= 4500):
        raise ValueError("invalid paired source-window budget")
    windows = {
        side: source_window(text, start_line=start, max_lines=line_count, max_chars=max_chars)
        for side, text, start in (("before", before, before_start), ("after", after, after_start))
    }
    for side, window in windows.items():
        if window["status"] != "ACQUIRED":
            return {"status": "UNAVAILABLE", "side": side, "error_kind": window["error_kind"]}
        if window["end_line"] - window["start_line"] + 1 != line_count:
            return {"status": "UNAVAILABLE", "side": side, "error_kind": "INCOMPLETE_PAIR_WINDOW"}
    left, right = windows["before"]["text"], windows["after"]["text"]
    if len(left) + len(right) > max_chars:
        return {"status": "UNAVAILABLE", "error_kind": "PAIR_WINDOW_CHAR_BUDGET"}
    return {"status": "ACQUIRED", "relation": "IDENTICAL" if left == right else "DIFFERENT",
            "windows": windows}


def first_difference_pair_starts(before, after, line_count):
    """Center fixed-size windows on the first changed physical line, without a diff search."""
    if type(line_count) is not int or not 1 <= line_count <= 40:
        raise ValueError("invalid paired source-window budget")
    left, right = (_physical_lines(text) for text in (before, after))
    common_length = min(len(left), len(right))
    first = next((i for i, (a, b) in enumerate(zip(left, right)) if a != b), common_length)
    if first == len(left) == len(right):
        return None
    desired = first - line_count // 2
    before_start, after_start = (max(0, min(desired, len(lines) - line_count)) + 1
                                 for lines in (left, right))
    return dict(before_start=before_start, after_start=after_start, first_difference_line=first + 1)


def validate_source_ranges(ranges, *, max_lines=80, max_chars=4500):
    """Validate a jointly bounded, ordered set before any source acquisition."""
    if (
        type(max_lines) is not int or not 1 <= max_lines <= 80
        or type(max_chars) is not int or not 1 <= max_chars <= 10000
        or not isinstance(ranges, (list, tuple)) or not 1 <= len(ranges) <= 8
    ):
        raise ValueError("invalid excerpt-set budget or ranges")
    checked = []
    for item in ranges:
        if (
            not isinstance(item, dict) or set(item) != {"start_line", "line_count"}
            or type(item["start_line"]) is not int or item["start_line"] < 1
            or type(item["line_count"]) is not int or item["line_count"] < 1
        ):
            raise ValueError("invalid source range")
        checked.append(dict(item))
    if sum(item["line_count"] for item in checked) > max_lines:
        raise ValueError("source ranges exceed shared line budget")
    ordered = sorted(checked, key=lambda item: item["start_line"])
    if any(
        left["start_line"] + left["line_count"] > right["start_line"]
        for left, right in zip(ordered, ordered[1:])
    ):
        raise ValueError("overlapping source ranges")
    return checked


def source_windows(text, ranges, *, max_lines=80, max_chars=4500):
    """Select disjoint exact ranges from one source under a shared budget.

    Unlike the single-window reader, no requested range is silently shortened
    at EOF or to fit characters. A failed set exposes no partial source text.
    Character cost is the sum of excerpt text plus one newline between ranges;
    metadata/JSON/prompt overhead is separate and must also be budgeted by callers.
    This optional primitive does not change any historical trial or live policy.
    """
    checked = validate_source_ranges(ranges, max_lines=max_lines, max_chars=max_chars)
    windows = []
    used = 0
    for index, item in enumerate(checked):
        window = source_window(
            text, start_line=item["start_line"],
            max_lines=item["line_count"], max_chars=max_chars,
        )
        if window["status"] != "ACQUIRED":
            return {"status": "FAILED", "error_kind": window["error_kind"],
                    "failed_range": index}
        if window["end_line"] - window["start_line"] + 1 != item["line_count"]:
            return {"status": "FAILED", "error_kind": "INCOMPLETE_REQUESTED_RANGE",
                    "failed_range": index}
        used += len(window["text"]) + bool(windows)
        if used > max_chars:
            return {"status": "FAILED", "error_kind": "SHARED_CHAR_BUDGET_EXCEEDED",
                    "failed_range": index}
        windows.append(window)
    return {
        "status": "ACQUIRED", "source_sha256": windows[0]["source_sha256"],
        "windows": windows, "selected_lines": sum(i["line_count"] for i in checked),
        "selected_chars": used,
    }
