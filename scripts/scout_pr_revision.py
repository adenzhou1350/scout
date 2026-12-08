"""Read one requested, already displayed public PR at immutable revisions.

These are partial patch excerpts, never a duplicate/fix/test verdict. All request
URLs are controller constructed; model text only selects a displayed PR number.
"""

import difflib
import hashlib
import re
import urllib.parse

SHA = re.compile(r"[0-9a-f]{40}")


def requested_pr_number(repo, sources, analysis):
    """Choose the first displayed PR explicitly named in bounded next_check.

    Do not infer requests from a title, hypothesis or duplicate-risk speculation.
    Multiple explicit requests use prose order, not search-result order; the caller
    reads only one. A foreign URL containing the same number is not a local #ref.
    """
    if not isinstance(repo, str) or not re.fullmatch(
        r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo
    ):
        return None
    if not isinstance(sources, list) or not isinstance(analysis, dict):
        return None
    request = analysis.get("next_check")
    if not isinstance(request, str):
        return None
    displayed = set()
    pattern = re.compile(
        r"https://github\.com/" + re.escape(repo) + r"/pull/([1-9][0-9]{0,9})"
    )
    for source in sources[:25]:
        if not isinstance(source, dict):
            continue
        url = source.get("url")
        match = pattern.fullmatch(url) if isinstance(url, str) else None
        if match and int(match[1]) <= 1_000_000_000:
            displayed.add(int(match[1]))
    # Match whole URLs first so a foreign URL or comment fragment cannot be
    # reinterpreted as a local number. Explicit PR labels are also requests;
    # an unlabelled number remains insufficient. No matched URL is fetched.
    for match in re.finditer(
        r"https?://[^\s<>\"']+|(?<![\w/#])"
        r"(?:#|(?:PR|pull\s+request)\s+#?)([1-9][0-9]{0,9})(?!\w)",
        request[:2000], re.I,
    ):
        if match[1]:
            number = int(match[1])
        else:
            local = pattern.fullmatch(match[0].rstrip(".,;:()"))
            number = int(local[1]) if local else None
        if number in displayed:
            return number
    return None


def _sha(value):
    if not isinstance(value, str) or not SHA.fullmatch(value):
        raise ValueError("invalid PR revision")
    return value


def _path(value):
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= 1024
        or any(part in ("", ".", "..") for part in value.split("/"))
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
        or any(char in value for char in "\\:")
    ):
        raise ValueError("invalid PR file path")
    return value


def _requested_paths(analysis, observed):
    """Rank only literal complete changed paths in the bounded next check.

    No suffix guessing, URL-derived paths or arbitrary fetch target. Returned
    paths must already be validated members of this immutable comparison.
    """
    request = analysis.get('next_check') if isinstance(analysis, dict) else None
    if not isinstance(request, str):
        return []
    request = re.sub(r'https?://[^\s<>"\']+', '', request[:2000])
    matches = []
    for path in observed:
        match = re.search(r'(?<![\w/.:?#%\\-])' + re.escape(path)
                          + r'(?![\w/.:?#%\\-])', request)
        if match:
            matches.append((match.start(), path))
    return [path for _, path in sorted(matches)[:3]]


def _comparison_merge_base(comparison, url, base):
    if (
        not isinstance(comparison, dict)
        or comparison.get("url") != url
        or not isinstance(comparison.get("base_commit"), dict)
        or comparison["base_commit"].get("sha") != base
        or not isinstance(comparison.get("merge_base_commit"), dict)
    ):
        raise ValueError("mismatched immutable PR comparison")
    return _sha(comparison["merge_base_commit"].get("sha"))


def _selected_file_comparison(context, repo, number, sources, analysis, base, head):
    """After an oversized comparison, read one already displayed path only.

    Page two omits the comparison's file/patch list, but retains the immutable
    merge-base metadata. It is not a second page of changed files. Read the
    same path at merge-base and head, never mutable PR files, redirects, guessed
    renames or model-supplied URLs. Missing/binary/oversized files still fail.
    """
    prefix = f"https://raw.githubusercontent.com/{repo}/"
    paths = []
    for source in sources[:25]:
        url = source.get("url") if isinstance(source, dict) else None
        if not isinstance(url, str) or not url.startswith(prefix):
            continue
        revision, sep, encoded = url[len(prefix):].partition("/")
        if sep and SHA.fullmatch(revision):
            path = _path(urllib.parse.unquote(encoded))
            if path not in paths:
                paths.append(path)
    if not paths:
        raise ValueError("oversized PR comparison has no displayed source path")
    requested = _requested_paths(analysis, paths)
    path = (requested or paths)[0]
    api = f"https://api.github.com/repos/{repo}"
    compare_url = f"{api}/compare/{base}...{head}"
    metadata = context._json(compare_url + "?per_page=1&page=2", limit=300_000)
    merge = _comparison_merge_base(metadata, compare_url, base)
    texts, identities = [], []
    for revision in (merge, head):
        url = prefix + revision + "/" + urllib.parse.quote(path, safe="/")
        text = context._read(url, limit=300_000, authenticated=False)
        if "\0" in text:
            raise ValueError("binary source is not supported")
        texts.append(text)
        identities.append({"revision": revision, "url": url,
                           "sha256": hashlib.sha256(text.encode()).hexdigest(),
                           "bytes": len(text.encode())})
    patch = []
    used = 0
    truncated = False
    for line in difflib.unified_diff(
        texts[0].splitlines(keepends=True), texts[1].splitlines(keepends=True),
        fromfile=merge + "/" + path, tofile=head + "/" + path,
    ):
        if not line.endswith(("\n", "\r")):
            line += "\n\\ No newline at end of file\n"
        remaining = 1800 - used
        if len(line) > remaining:
            patch.append(line[:remaining])
            truncated = True
            break
        patch.append(line)
        used += len(line)
    excerpt = "".join(patch)
    if not excerpt:
        excerpt = "[No textual difference at this selected path; other paths unexamined]"
    if truncated:
        excerpt += "\n[patch excerpt truncated]"
    text = (
        f"Observed PR #{number}: https://github.com/{repo}/pull/{number}\n"
        f"base={base}; head={head}; merge_base={merge}\n"
        "Full comparison exceeded the 300000-byte read budget. Changed-file list "
        "unavailable. Partial same-path merge-base-to-head comparison for one "
        "already displayed source path only; no rename resolution, exhaustive "
        "PR coverage, current-main applicability, test or fixed verdict.\n"
        f"file={path}\n{excerpt}"
    )
    return [{"url": f"https://github.com/{repo}/compare/{base}...{head}",
             "text": text, "truncated": True, "pr_number": number,
             "base_commit": base, "head_commit": head, "merge_base_commit": merge,
             "pr_revision_excerpt": True, "patch_exhaustive": False,
             "observed_files": None, "displayed_files": [path],
             "comparison_acquisition": "selected_file_after_compare_budget",
             "changed_file_list_available": False,
             "selected_source_identities": identities}]


def pr_revision_sources(context, repo, number, sources, *, analysis=None):
    """Bounded reads plus public-visibility checks; no mutable files endpoint.

    Refresh the PR metadata every call. Compare BASE...HEAD at its observed SHAs,
    so a force push between requests cannot silently substitute different bytes.
    GitHub's compare API caps files at 300 and may omit/truncate patches. Select
    up to three files, prioritizing explicitly requested complete changed paths
    then already displayed source paths, with 1,800 characters per patch. The
    optional analysis never supplies a network target. Without it the original
    ordering is unchanged. An oversized response permits one same-path source
    comparison, not a larger response or a complete PR diff. Never interpret
    omission as absence or coverage.
    """
    repo = context._public(repo)
    if type(number) is not int or not 1 <= number <= 1_000_000_000:
        raise ValueError("invalid PR number")
    api = f"https://api.github.com/repos/{repo}"
    html = f"https://github.com/{repo}"
    pr = context._json(f"{api}/pulls/{number}", limit=300_000)
    if (
        not isinstance(pr, dict)
        or type(pr.get("number")) is not int
        or pr["number"] != number
        or pr.get("html_url") != f"{html}/pull/{number}"
    ):
        raise ValueError("invalid PR identity")
    base, head = pr.get("base"), pr.get("head")
    if not isinstance(base, dict) or not isinstance(head, dict):
        raise ValueError("missing PR revisions")
    base_repo, head_repo = base.get("repo"), head.get("repo")
    if (
        not isinstance(base_repo, dict)
        or base_repo.get("full_name") != repo
        or not isinstance(head_repo, dict)
        or head_repo.get("private") is not False
        or head_repo.get("visibility") != "public"
    ):
        raise ValueError("non-public or mismatched PR repository")
    context._public(head_repo.get("full_name"))
    base_sha, head_sha = _sha(base.get("sha")), _sha(head.get("sha"))
    compare_url = f"{api}/compare/{base_sha}...{head_sha}"
    try:
        comparison = context._json(compare_url + "?per_page=1&page=1", limit=300_000)
    except ValueError as exc:
        if str(exc) not in {"source exceeds read budget", "public source exceeds read budget"}:
            raise
        return _selected_file_comparison(
            context, repo, number, sources, analysis, base_sha, head_sha,
        )
    merge_base = _comparison_merge_base(comparison, compare_url, base_sha)
    files = comparison.get("files")
    if not isinstance(files, list) or len(files) > 300:
        raise ValueError("invalid bounded PR file list")
    observed = {}
    for item in files:
        if not isinstance(item, dict):
            raise ValueError("invalid PR file")
        path = _path(item.get("filename"))
        if path in observed:
            raise ValueError("duplicate PR file")
        if item.get("previous_filename") is not None:
            _path(item["previous_filename"])
        observed[path] = item
    preferred = set()
    prefix = f"https://raw.githubusercontent.com/{repo}/"
    for source in sources[:25]:
        url = source.get("url", "") if isinstance(source, dict) else ""
        if isinstance(url, str) and url.startswith(prefix):
            revision, separator, path = url[len(prefix) :].partition("/")
            if separator and SHA.fullmatch(revision):
                preferred.add(urllib.parse.unquote(path))
    requested = _requested_paths(analysis, observed)
    request_order = {path: index for index, path in enumerate(requested)}
    paths = sorted(observed, key=lambda path: (
        0 if path in request_order else 1 if path in preferred else 2,
        request_order.get(path, 0), path))[:3]
    text = [
        f"Observed PR #{number}: {html}/pull/{number}",
        f"base={base_sha}; head={head_sha}; merge_base={merge_base}",
        "Partial immutable BASE...HEAD patch excerpts (merge-base to head), not "
        "full files, coverage, tests, merge status or proof a reported bug is fixed. "
        "API file list is capped at 300; absent/short patches may be omitted by "
        "the API. Only the first requested displayed PR is inspected.",
    ]
    for path in paths:
        item = observed[path]
        text.append(f"\nfile={path}; previous_filename={item.get('previous_filename')}")
        patch = item.get("patch")
        if not isinstance(patch, str):
            text.append("[API supplied no patch; binary/omission not distinguished]")
        else:
            text.append(patch[:1800])
            if len(patch) > 1800:
                text.append("[patch excerpt truncated]")
    return [
        {
            "url": f"{html}/compare/{base_sha}...{head_sha}",
            "text": "\n".join(text),
            "truncated": True,
            "pr_number": number,
            "base_commit": base_sha,
            "head_commit": head_sha,
            "merge_base_commit": merge_base,
            "pr_revision_excerpt": True,
            "patch_exhaustive": False,
            "observed_files": len(files),
            "displayed_files": paths,
            # Metadata already present in this immutable comparison. These
            # paths are acquisition hints, never test contents or execution.
            "changed_test_paths": sorted(
                path for path, item in observed.items()
                if path.startswith(("tests/", "test/")) and item.get("status") != "removed"
            )[:8],
            **({"requested_changed_paths": requested} if requested else {}),
        }
    ]
