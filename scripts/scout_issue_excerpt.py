"""Literal bounded issue excerpts; never infer ownership or authorize actions."""

import re

OMISSION = "\n[... middle of issue omitted ...]\n"
_RELATIVE_PATH = (r"([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+){1,15}"
                  r"\.[A-Za-z0-9]{1,8})")
_COMPACT_TRACEBACK = re.compile(
    r"(?m)^[ \t]*(?:\.{3}[ \t]+)?" + _RELATIVE_PATH
    + r":[1-9][0-9]{0,6}[ \t]+(?:in[ \t]+)?"
      r"([A-Za-z_][A-Za-z0-9_]{0,127})[ \t]*\r?$"
)


def issue_traceback_hints(text):
    """At most eight literal path/name pairs; not current lines or bindings."""
    if not isinstance(text, str):
        return []
    frames = []
    for match in _COMPACT_TRACEBACK.finditer(text[:16000]):
        path, name = match.groups()
        frame = {'path': path, 'name': name}
        if (len(path) <= 240 and not {'.', '..'}.intersection(path.split('/'))
                and frame not in frames):
            frames.append(frame)
            if len(frames) == 8:
                break
    return frames


def observed_author(item):
    """Bounded API user.login only, never infer identity from quoted prose.

    This labels the author of a supplied body, not maintainer authority,
    consent, assignment, ownership, account authenticity or an execution result.
    Missing/deleted/malformed users remain unknown rather than guessed.
    """
    user = item.get('user') if isinstance(item, dict) else None
    login = user.get('login') if isinstance(user, dict) else None
    if (isinstance(login, str) and
            re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9-]{0,38}(?:\[bot\])?', login)):
        return {'observed_author_login': login}
    return {}


def issue_source_path_hints(text):
    """At most eight inline/compact-trace relative paths before excerpting.

    These are routing hints, never URLs, commands or proof of a definition.
    The consumer must resolve them against the observed public repository tree.
    """
    if not isinstance(text, str):
        return []
    text = text[:16000]
    paths, candidates = [], []
    pattern = (_RELATIVE_PATH + r"(?:(?:::[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)"
               r"|(?::\d{1,7}(?:-\d{1,7})?))?")
    for inline in re.finditer(r"(?<!`)`([^`\n]{1,300})`(?!`)", text):
        match = re.fullmatch(pattern, inline[1])
        if match is not None:
            candidates.append((inline.start(), match[1]))
    # Compact traceback rows also name literal paths. Require a complete row,
    # positive line and function name; do not mine URLs or arbitrary log prose.
    candidates.extend((match.start(), match[1]) for match in _COMPACT_TRACEBACK.finditer(text))
    for _, path in sorted(candidates):
        if (len(path) <= 240 and not {'.', '..'}.intersection(path.split('/'))
                and path not in paths):
            paths.append(path)
            if len(paths) == 8:
                break
    return paths


def _middle_work_section(text, earliest, budget, *, failure_section=False):
    """Locate one literal section outside simple Markdown fences."""
    cursor, start, body_start, fence = 0, None, None, None
    for line in text.splitlines(keepends=True):
        if start is not None and cursor - start >= budget:
            if text[body_start:start + budget].strip():
                return start, start + budget
            start = body_start = None
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
        if marker:
            token = marker[1]
            if fence is None:
                fence = token
            elif token[0] == fence[0] and len(token) >= len(fence) and not line[marker.end():].strip():
                fence = None
        elif fence is None:
            heading = re.match(r"^ {0,3}#{1,6}[ \t]+(.{1,200})", line)
            if heading is None:
                # Reports also use a standalone bold label for diagnosis.
                # Keep literal section text within the same excerpt budget;
                # a bold phrase inside prose or a code fence is not a heading.
                heading = re.fullmatch(
                    r" {0,3}\*\*([^*\r\n]{1,100})\*\*"
                    r"(?:[ \t]+\([^\r\n]{0,200}\))?[ \t]*:?[ \t]*",
                    line.rstrip("\r\n"),
                )
            if start is not None and (heading or line.startswith(OMISSION.strip())):
                if text[body_start:cursor].strip():
                    return start, min(cursor, start + budget)
                start = body_start = None
            pattern = (
                r"^(?:🐛[\ufe0e\ufe0f]?[ \t]*)?(?:describe[ \t]+the[ \t]+bug|bug[ \t]+description|"
                r"(?:actual|observed)[ \t]+behavior)[ \t]*:?$"
                if failure_section else
                r"\b(?:workaround|patch|proposed[ \t]+fix|suggested[ \t]+fix|"
                r"(?:root[ \t]+)?cause)\b|^what[ \t]+we[ \t]+changed$"
            )
            if heading and cursor >= earliest and re.search(pattern, heading[1], re.I):
                start = cursor
                body_start = cursor + len(line)
        cursor += len(line)
    if start is not None and text[body_start:min(len(text), start + budget)].strip():
        return start, min(len(text), start + budget)
    return None


def _spans_excerpt(text, limit, spans):
    """Join literal spans and ends, merging overlap within the same budget."""
    remaining = limit - sum(b-a for a, b in spans) - (len(spans)+1)*len(OMISSION)
    if remaining <= 0:
        return None
    tail = remaining // 3
    windows = sorted([(0, remaining-tail), *spans, (len(text)-tail, len(text))])
    merged = []
    for start, end in windows:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return OMISSION.join(text[a:b] for a, b in merged)


def _quoted_lines_excerpt(text, limit, quotes):
    """Prior citations are hints only: select literal lines still present now."""
    budget = min(1000, limit // 3)
    spans = []
    for quote in quotes[:5]:
        if (not isinstance(quote, str) or not 1 <= len(quote) <= 300
                or OMISSION.strip() in quote or text.count(quote) != 1):
            continue
        start = text.index(quote)
        end = start + len(quote)
        start = text.rfind('\n', 0, start) + 1
        stop = text.find('\n', end)
        end = len(text) if stop == -1 else stop
        # Keep the complete line, including adjacent qualifications. A long or
        # ambiguous line is unavailable, not permission to paraphrase a quote.
        span = (start, end)
        if span in spans or end - start + len(OMISSION) > budget:
            continue
        spans.append(span)
        budget -= end - start + len(OMISSION)
    if not spans:
        return None
    return _spans_excerpt(text, limit, spans)


def issue_text_excerpt(text, limit, *, quotes=()):
    """Keep ends/work or failure section, or current lines of prior citations.

    Citation hints do not validate a claim or bring missing source text back.
    Overlong/ambiguous lines and small budgets retain ordinary excerpting.
    """
    if not isinstance(text, str) or type(limit) is not int or limit < 128:
        raise ValueError("issue excerpt needs text and a limit of at least 128")
    if not isinstance(quotes, (tuple, list)) or len(quotes) > 5:
        raise ValueError("issue excerpt supports at most five citation hints")
    if len(text) <= limit:
        return text
    if quotes and limit >= 512:
        anchored = _quoted_lines_excerpt(text, limit, quotes)
        if anchored is not None:
            return anchored
    available = limit - len(OMISSION)
    tail = available // 3
    if limit >= 512:
        middle_budget = min(1000, limit // 3)
        if OMISSION.strip() in text:
            # Re-excerpting an already shortened page must not discard the
            # other section simply because its position moved toward an end.
            work = _middle_work_section(text, 0, middle_budget)
            failure = _middle_work_section(text, 0, middle_budget, failure_section=True)
            if (work is not None and failure is not None and work != failure
                    and sum(b-a for a, b in (work, failure)) <= limit // 2):
                anchored = _spans_excerpt(text, limit, [work, failure])
                if anchored is not None:
                    return anchored
        reserved = limit - middle_budget - 2 * len(OMISSION)
        middle = _middle_work_section(text, reserved - reserved // 3, middle_budget)
        protected_tail = 0
        if middle is None or middle[0] >= len(text) - tail:
            failure = _middle_work_section(
                text, reserved - reserved // 3, middle_budget, failure_section=True,
            )
            if failure is not None:
                # A fix already in the ordinary tail must not suppress the
                # failure window, or be clipped to make room for that window.
                if middle is not None:
                    protected_tail = len(text) - middle[0]
                middle = failure
        if middle is not None:
            start, end = middle
            remaining = limit - (end - start) - 2 * len(OMISSION)
            end_budget = max(remaining // 3, protected_tail)
            head_budget = remaining - end_budget
            if 0 < head_budget <= start < end <= len(text) - end_budget:
                return (text[:head_budget] + OMISSION + text[start:end]
                        + OMISSION + text[-end_budget:])
    return text[: available - tail] + OMISSION + text[-tail:]


def issue_evidence(url, title, body, *, already_truncated=False, limit=5000):
    text = title + "\n" + body
    return {
        "url": url,
        "text": issue_text_excerpt(text, limit),
        "truncated": bool(already_truncated) or len(text) > limit,
        "issue_excerpt": "head-tail",
    }
