"""Reuse bounded, already displayed code without fetching or asserting a verdict."""

import json
import re
import tokenize
from copy import deepcopy
from urllib.parse import unquote

from scout_requested_definition import (
    matches_complete_python_definition,
    verified_blob_text,
    verified_numbered_source_range,
)
from scout_source_window import _physical_lines

MAX_SOURCES = 16
MAX_TEXT_BYTES = 12_000


def prior_source_context(packet, snapshot, sources, cached_source):
    """Return missing same-pin source regions, verified against cached Git bytes.

    This is context, never fresh evidence. The caller must establish a new read
    before adding it and may omit whole regions under the unchanged prompt cap.
    Different definitions at the same URL are not interchangeable. Missing cache
    entries abstain; this function never requests a network read.
    """
    if (not isinstance(packet, dict) or not isinstance(snapshot, dict)
            or not isinstance(sources, list) or not callable(cached_source)):
        return []
    repo, commit = packet.get('repo'), snapshot.get('commit')
    prior = packet.get('sources')
    if (not isinstance(repo, str) or not isinstance(commit, str)
            or re.fullmatch(r'[0-9a-f]{40}', commit) is None
            or not isinstance(prior, list) or not isinstance(snapshot.get('files'), list)
            or not isinstance(snapshot.get('blobs'), dict)):
        return []
    prefix = f'https://raw.githubusercontent.com/{repo}/{commit}/'
    files, cache, kept, size = set(snapshot['files']), {}, [], 0
    for source in prior[:MAX_SOURCES]:
        if not isinstance(source, dict):
            continue
        url, text = source.get('url'), source.get('text')
        if not isinstance(url, str) or not url.startswith(prefix) or not isinstance(text, str):
            continue
        # A broad window can later be clipped by packet fitting. Keep a compact
        # complete definition beside it; an identical/complete supplied region
        # can stand in for that definition. Same URL alone is never enough.
        if any(s.get('url') == url and text in s.get('text', '')
               and (text == s.get('text') or source.get('requested_definition_complete') is not True
                    or s.get('requested_definition_complete') is True) for s in sources + kept):
            continue
        path = unquote(url[len(prefix):])
        if path not in files:
            continue
        try:
            nbytes = len(text.encode('utf-8'))
            if (not nbytes or size + nbytes > MAX_TEXT_BYTES
                    or len(json.dumps(source, ensure_ascii=True).encode()) > 20_000):
                continue
            if path not in cache:
                cache[path] = verified_blob_text(
                    cached_source(repo, commit, path), snapshot['blobs'], path,
                )
            raw = cache[path]
            if raw is None or verified_numbered_source_range(source, _physical_lines(raw)) is None:
                continue
            if source.get('requested_definition_complete') is True and (
                    not path.endswith('.py') or not matches_complete_python_definition(source, raw)):
                continue
        except (OSError, ValueError, TypeError, SyntaxError, tokenize.TokenError,
                RecursionError, UnicodeError):
            continue
        kept.append(deepcopy(source))
        size += nbytes
    return kept
