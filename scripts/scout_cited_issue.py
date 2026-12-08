"""A verified displayed issue citation may supply one related-work query.

Never adopt it as candidate focus, fetch a model URL or classify duplication.
"""

import hashlib
import json
import re

try:
    from .scout_issue_excerpt import issue_evidence, observed_author
except ImportError:
    from scout_issue_excerpt import issue_evidence, observed_author


class CommentAnchorUnavailable(ValueError):
    """A verified current body does not contain a unique requested anchor."""


def issue_behavior_terms(repo, number, sources, analysis):
    """Two report-quoted identifiers may replace a number-only PR query.

    Preserve report order, not model ranking. Both literals must also occur in
    the current hypothesis/next check. This is a lexical hint, not ownership,
    supported semantics, a request to follow URLs or proof of duplication.
    """
    if (not isinstance(repo, str)
            or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo)
            or type(number) is not int or not 1 <= number <= 1_000_000_000
            or not isinstance(sources, list) or not isinstance(analysis, dict)):
        return ()
    url = f"https://github.com/{repo}/issues/{number}"
    reports = {s['text'] for s in sources[:25]
               if isinstance(s, dict) and s.get('url') == url
               and isinstance(s.get('text'), str)}
    if len(reports) != 1:
        return ()
    discussion = ' '.join(analysis[k][:4000] for k in ('hypothesis', 'next_check')
                          if isinstance(analysis.get(k), str))
    terms = []
    for match in re.finditer(r'(?<!`)`([A-Za-z][A-Za-z0-9_]{2,63})`(?!`)',
                             next(iter(reports))[:9000]):
        term = match[1]
        if ('_' in term and term not in terms
                and re.search(r'(?<![A-Za-z0-9_])' + re.escape(term)
                              + r'(?![A-Za-z0-9_])', discussion)):
            terms.append(term)
            if len(terms) == 2:
                return tuple(terms)
    return ()


def requested_issue_number(repo, sources, analysis):
    """First explicit next-check reference to an already displayed canonical issue."""
    if not isinstance(repo, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        return None
    if not isinstance(sources, list) or not isinstance(analysis, dict):
        return None
    request = analysis.get('next_check')
    if not isinstance(request, str):
        return None
    pattern = re.compile(r'https://github\.com/'+re.escape(repo)+r'/issues/([1-9][0-9]{0,9})')
    displayed = set()
    for source in sources[:25]:
        match = pattern.fullmatch(source.get('url', '')) if isinstance(source, dict) and isinstance(source.get('url'), str) else None
        if match and int(match[1]) <= 1_000_000_000:
            displayed.add(int(match[1]))
    for match in re.finditer(r'https?://[^\s<>"\']+|(?<![\w/#])#([1-9][0-9]{0,9})(?!\w)', request[:2000]):
        local = pattern.fullmatch(match[0].rstrip('.,;:()')) if not match[1] else None
        number = int(match[1]) if match[1] else int(local[1]) if local else None
        if number in displayed:
            return number
    return None


def related_issue_body(context, repo, number):
    """One controller-constructed body GET, not a recursive issue/PR crawl."""
    repo = context._public(repo)
    if type(number) is not int or not 1 <= number <= 1_000_000_000:
        raise ValueError('invalid related issue number')
    url = f'https://github.com/{repo}/issues/{number}'
    item = context._json(f'https://api.github.com/repos/{repo}/issues/{number}')
    if (not isinstance(item, dict) or type(item.get('number')) is not int
            or item['number'] != number or 'pull_request' in item
            or item.get('html_url') != url
            or not all(isinstance(item.get(key), str) for key in ('title', 'body'))):
        raise ValueError('related issue response identity mismatch')
    source = issue_evidence(url, item['title'], item['body'])
    source.update(observed_author(item))
    source['related_issue_expansion'] = dict(
        number=number, candidate_focus_adopted=False,
        scope='One bounded current body, possibly head-tail clipped; no comments, timeline, recursive links, fix/merge verdict or publication authority.')
    return source


def parse_issue_comment_request(analysis):
    """Parse bounded intent only; an ID here has no fetch authority."""
    if not isinstance(analysis, dict):
        return None
    request = analysis.get("next_check")
    if not isinstance(request, str):
        return None
    matches = list(re.finditer(
        r'(?<!\w)comment\(\s*([1-9][0-9]{0,18})\s*'
        r'(?:,\s*("(?:[^"\\\r\n]|\\.)*")\s*)?\)', request[:2000],
    ))
    if len(matches) != 1:
        return None
    match = matches[0]
    comment_id = int(match[1])
    if comment_id > 10**18:
        return None
    try:
        anchor = json.loads(match[2]) if match[2] else ""
        anchor.encode("utf-8")
    except ValueError:
        return None
    if (match[2] and not 1 <= len(anchor.strip()) <= 120) or len(anchor) > 120:
        return None
    return comment_id, anchor


def requested_issue_comment(repo, sources, analysis):
    """Resolve one comment(ID, "literal anchor") against displayed identities.

    The anchor may name text omitted from the excerpt. It is a bounded search
    hint, never evidence until found uniquely in the freshly read comment.
    """
    if (not isinstance(repo, str)
            or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo)
            or not isinstance(sources, list)):
        return None
    request = parse_issue_comment_request(analysis)
    if request is None:
        return None
    comment_id, anchor = request
    urls = {source.get("url") for source in sources[:25]
            if isinstance(source, dict) and isinstance(source.get("url"), str)}
    pattern = re.compile(r"https://github\.com/" + re.escape(repo)
                         + r"/issues/([1-9][0-9]{0,9})#issuecomment-"
                         + str(comment_id))
    parents = {int(m[1]) for url in urls if (m := pattern.fullmatch(url))
               and int(m[1]) <= 1_000_000_000
               and url.split("#", 1)[0] in urls}
    return (parents.pop(), comment_id, anchor) if len(parents) == 1 else None


def related_issue_comment(context, repo, number, comment_id, anchor):
    """One controller-owned GET and <=5000 literal characters, not a summary."""
    repo = context._public(repo)
    if (type(number) is not int or not 1 <= number <= 1_000_000_000
            or type(comment_id) is not int or not 1 <= comment_id <= 10**18
            or not isinstance(anchor, str) or len(anchor) > 120):
        raise ValueError("invalid requested issue comment")
    api = f"https://api.github.com/repos/{repo}"
    url = f"https://github.com/{repo}/issues/{number}#issuecomment-{comment_id}"
    item = context._json(f"{api}/issues/comments/{comment_id}", limit=300_000)
    if (not isinstance(item, dict) or type(item.get("id")) is not int
            or item["id"] != comment_id or item.get("html_url") != url
            or item.get("issue_url") != f"{api}/issues/{number}"
            or not isinstance(item.get("body"), str)):
        raise ValueError("issue comment response identity mismatch")
    body = item["body"]
    position = body.find(anchor) if anchor else 0
    if anchor and (position < 0 or position != body.rfind(anchor)):
        raise CommentAnchorUnavailable("issue comment anchor absent or ambiguous")
    start = max(0, position - 64)
    end = min(len(body), start + 4800)
    text = (("[... earlier comment text omitted ...]\n" if start else "")
            + body[start:end]
            + ("\n[... later comment text omitted ...]" if end < len(body) else ""))
    source = {
        "url": url, "text": text, "truncated": start > 0 or end < len(body),
        "issue_comment_expansion": {
            "comment_id": comment_id, "body_chars": len(body),
            "body_sha256": hashlib.sha256(body.encode()).hexdigest(),
            "retrieved_start": start, "retrieved_end": end,
            "scope": "Literal comment window, not verified facts or complete coverage; "
                     "packet packing may shrink it further. No linked URLs are followed.",
        },
    }
    if anchor:
        source.update(exact_hint=anchor, exact_hint_matched=True)
    source.update(observed_author(item))
    return source


def cited_issue_number(repo, sources, analysis):
    """Return one displayed, exactly quoted related-work target.

    An explicit next-check target disambiguates verified citations; without one,
    multiple issues abstain. The requested issue must itself be exactly quoted.
    Inspect at most five citations and 25 bounded source excerpts. Malformed,
    cross-repository, comment-only and invented references abstain.
    A comment additionally requires its canonical parent issue to be displayed.
    The caller constructs its existing controller-owned API query from the number.
    """
    if not isinstance(repo, str) or not re.fullmatch(
        r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo
    ):
        return None
    if not isinstance(sources, list) or not isinstance(analysis, dict):
        return None
    evidence = analysis.get("evidence")
    if not isinstance(evidence, list):
        return None
    pattern = re.compile(
        r"(https://github\.com/" + re.escape(repo)
        + r"/issues/([1-9][0-9]{0,9}))(?:#issuecomment-([1-9][0-9]{0,18}))?"
    )
    displayed = {}
    for source in sources[:25]:
        if not isinstance(source, dict):
            continue
        url, text = source.get("url"), source.get("text")
        if isinstance(url, str) and isinstance(text, str) and len(text) <= 10000:
            displayed.setdefault(url, []).append(text)
    numbers = set()
    for reference in evidence[:5]:
        if not isinstance(reference, dict):
            continue
        url, quote = reference.get("url"), reference.get("quote")
        if not isinstance(url, str) or not isinstance(quote, str):
            continue
        match = pattern.fullmatch(url)
        if (
            match
            and int(match[2]) <= 1_000_000_000
            and (
                match[3] is None
                or (int(match[3]) <= 10**18 and match[1] in displayed)
            )
            and 20 <= len(quote.strip()) <= 600
            and any(quote in text for text in displayed.get(url, []))
        ):
            numbers.add(int(match[2]))
    requested = requested_issue_number(repo, sources, analysis)
    if requested is not None:
        return requested if requested in numbers else None
    return numbers.pop() if len(numbers) == 1 else None
