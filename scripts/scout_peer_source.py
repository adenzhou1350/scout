"""Read one selected public PR source pair; no queue, target execution or verdict."""
import hashlib
import re
import urllib.parse
from copy import deepcopy

from scout_issue_excerpt import issue_evidence, observed_author
from scout_pr_revision import _path, _sha, pr_revision_sources


def inherited_peer_description(packet, repo, peer_pr, head):
    """Reuse one originally observed description, never a model/search summary.

    This is historical author context for the same pinned chain, not a fresh
    PR lookup, source proof, test verdict or authority to adopt another PR.
    """
    if not isinstance(packet, dict) or packet.get("repo") != repo:
        return None
    research = packet.get("research")
    if (not isinstance(research, dict) or research.get("source_ref") != head
            or research.get("peer_pr") != peer_pr or not isinstance(peer_pr, dict)
            or type(peer_pr.get("number")) is not int):
        return None
    url = f"https://github.com/{repo}/pull/{peer_pr['number']}"
    sources = packet.get("sources")
    if not isinstance(sources, list):
        return None
    observed = [source for source in sources if isinstance(source, dict)
                and source.get("url") == url
                and source.get("observed_report_kind") == "pull_request"
                and source.get("observed_head_commit") == head
                and source.get("observed_author_login") == peer_pr.get("author_login")
                and isinstance(source.get("text"), str) and 0 < len(source["text"]) <= 1600
                and isinstance(source.get("description_content_sha256"), str)
                and re.fullmatch(r"[0-9a-f]{64}", source["description_content_sha256"])]
    if len(observed) != 1:
        return None
    return {**deepcopy(observed[0]), "retained_author_description": True}


def _source(context, repo, snapshot, path, request_hints, max_lines, start=None):
    commit = snapshot["commit"]
    if path not in snapshot["files"]:
        return {"status": "NOT_IN_OBSERVED_REGULAR_FILE_TREE", "commit": commit}
    options = {"start": start} if start is not None else {}
    evidence = context.source(repo, commit, path, request_hints=request_hints, max_lines=max_lines, **options)
    expected_url = f"https://raw.githubusercontent.com/{repo}/{commit}/" + urllib.parse.quote(path, safe="/")
    if evidence.get("url") != expected_url:
        raise ValueError("source window has mismatched immutable identity")
    raw = context.cached_source_text(repo, commit, path)
    if not isinstance(raw, str):
        raise ValueError("complete source unavailable for Git blob verification")
    body = raw.encode("utf-8")
    if len(body) > 1_000_000 or b"\0" in body:
        raise ValueError("source body exceeds regular-text observation budget")
    blob = hashlib.sha1(b"blob " + str(len(body)).encode() + b"\0" + body).hexdigest()
    if blob != snapshot["blobs"].get(path):
        raise ValueError("source body does not match the immutable Git blob")
    return {"status": "VERIFIED_BODY", "commit": commit, "git_blob": blob,
            "sha256": hashlib.sha256(body).hexdigest(), "bytes": len(body), "evidence": evidence}


def _test_mentions(body, snapshot):
    """Literal pytest file arguments, not commands, generated files or test results."""
    if not isinstance(body, str):
        return []
    text = re.sub(r"https?://[^\s<>\"']+", "", body[:5000])
    paths = list(dict.fromkeys(re.findall(
        r"(?<![\w])pytest[ \t]+(tests/[A-Za-z0-9_./-]+\.py)(?=[:\s]|$)", text,
    )))[:8]
    rows = []
    roots = snapshot.get("tree_roots")
    tests_observed = (isinstance(roots, list) and (not roots or "tests" in roots)
                      and snapshot.get("truncated") is False
                      and snapshot.get("skipped_paths") == 0)
    for path in paths:
        try:
            _path(path)
        except ValueError:
            continue
        rows.append({"path": path,
                     "observation": "OBSERVED_REGULAR_FILE" if path in snapshot["files"]
                     else "NOT_IN_OBSERVED_REGULAR_FILE_TREE" if tests_observed
                     else "TREE_COVERAGE_UNKNOWN",
                     "test_execution_proved": False})
    return rows


def _description(pr, url, head_sha, *, changed_tests=()):
    """Use metadata already read; author prose is mutable, not source proof."""
    title, body = pr.get("title"), pr.get("body")
    if not isinstance(title, str) or not title.strip() or body is not None and not isinstance(body, str):
        return None
    body = body or ""
    tests = list(changed_tests[:8])
    label = "[Observed changed test paths at this head; sample only, not contents or execution]"
    while tests and len(label + "\n" + "\n".join(tests)) > 600:
        tests.pop()
    hint = "\n\n" + label + "\n" + "\n".join(tests) if tests else ""
    evidence = issue_evidence(url, title, body, limit=1600 - len(hint))
    if hint:
        evidence["text"] += hint
        evidence["changed_test_paths"] = tests
        evidence["changed_test_path_scope"] = (
            "Partial immutable comparison list, intersected with observed regular head files. "
            "Not complete test coverage or independently verified author claims."
        )
    evidence.update(observed_author(pr))
    evidence.update({
        "observed_report_kind": "pull_request",
        "observed_report_state": pr.get("state"),
        "observed_head_commit": head_sha,
        "description_content_sha256": hashlib.sha256((title + "\n" + body).encode()).hexdigest(),
        "description_scope": "Mutable author-supplied description observed with this head; "
                             "claims and test results are not independently verified.",
    })
    return evidence


def read_peer_source(context, repo, number, path, *, source_prefixes,
                     request_hints="", max_lines=120, head_start=None, merge_base_start=None):
    """Capture a scoped same-path merge-base/head pair through existing readers.

    Caller-selected paths must exist in the observed head tree and comparison.
    Public visibility and immutable comparisons use the existing PR reader.
    An oversized comparison retains its partial same-path fallback. Verified
    differing Git blobs can establish a change at that path, never full PR coverage.
    """
    path = _path(path)
    if (not isinstance(source_prefixes, (list, tuple)) or not 1 <= len(source_prefixes) <= 16
            or any(not isinstance(p, str) or not p or len(p) > 512 for p in source_prefixes)):
        raise ValueError("source_prefixes needs bounded explicit source selections")
    for prefix in source_prefixes:
        _path(prefix.rstrip("/"))
    if not any(path.startswith(prefix) for prefix in source_prefixes):
        raise ValueError("selected PR path is outside the owner source scope")
    if (type(number) is not int or not 1 <= number <= 1_000_000_000
            or type(max_lines) is not int or not 20 <= max_lines <= 160
            or any(start is not None and (type(start) is not int or not 1 <= start <= 1_000_000_000)
                   for start in (head_start, merge_base_start))
            or not isinstance(request_hints, str) or len(request_hints) > 2000):
        raise ValueError("invalid bounded peer source request")
    repo = context._public(repo)
    pr = context._json(f"https://api.github.com/repos/{repo}/pulls/{number}", limit=300_000)
    if not isinstance(pr, dict):
        raise ValueError("invalid peer PR metadata")
    url = f"https://github.com/{repo}/pull/{number}"
    base, head = pr.get("base"), pr.get("head")
    if (type(pr.get("number")) is not int or pr.get("number") != number or pr.get("html_url") != url
            or not isinstance(base, dict) or not isinstance(head, dict)
            or not isinstance(base.get("repo"), dict) or base["repo"].get("full_name") != repo
            or not isinstance(head.get("repo"), dict)
            or head["repo"].get("private") is not False
            or head["repo"].get("visibility") != "public"):
        raise ValueError("invalid or non-public peer PR identity")
    context._public(head["repo"].get("full_name"))
    base_sha, head_sha = _sha(base.get("sha")), _sha(head.get("sha"))
    head_tree = context.snapshot(repo, head_sha)
    if head_tree.get("commit") != head_sha or path not in head_tree["files"]:
        raise ValueError("selected source not observed at the exact PR head")
    head_source = _source(context, repo, head_tree, path, request_hints, max_lines, head_start)
    patches = pr_revision_sources(context, repo, number, [head_source["evidence"]],
                                  analysis={"next_check": path})
    if len(patches) != 1:
        raise ValueError("missing immutable peer comparison")
    comparison = patches[0]
    if comparison.get("base_commit") != base_sha or comparison.get("head_commit") != head_sha:
        raise ValueError("PR revisions changed during source capture")
    if path not in comparison.get("displayed_files", []):
        raise ValueError("selected path not observed in this comparison")
    merge = _sha(comparison.get("merge_base_commit"))
    base_tree = context.snapshot(repo, merge)
    if base_tree.get("commit") != merge:
        raise ValueError("source tree does not match the comparison merge-base")
    base_source = _source(context, repo, base_tree, path, request_hints, max_lines, merge_base_start)
    known_changed = comparison.get("changed_file_list_available", True) is True
    changed_basis = "api_changed_file_list" if known_changed else "unknown"
    if (not known_changed
            and comparison.get("comparison_acquisition") == "selected_file_after_compare_budget"
            and base_source["status"] == head_source["status"] == "VERIFIED_BODY"
            and base_source["git_blob"] != head_source["git_blob"]):
        known_changed = True
        changed_basis = "verified_same_path_git_blob_difference"
    return {
        "repo": repo, "pr_number": number, "url": url,
        "author_login": pr["user"].get("login") if isinstance(pr.get("user"), dict) else None,
        "state_observed": pr.get("state"), "base_commit": base_sha,
        "head_commit": head_sha, "merge_base_commit": merge, "path": path,
        "changed_file_membership_observed": known_changed,
        "changed_file_membership_basis": changed_basis,
        "head_tree_scope": {k: head_tree.get(k) for k in ("tree_roots", "truncated", "skipped_paths")},
        "merge_base_tree_scope": {k: base_tree.get(k) for k in ("tree_roots", "truncated", "skipped_paths")},
        "merge_base_source": base_source, "head_source": head_source,
        "comparison": comparison, "referenced_tests": _test_mentions(pr.get("body"), head_tree),
        "description_source": _description(
            pr, url, head_sha,
            changed_tests=[p for p in comparison.get("changed_test_paths", [])
                           if p in head_tree["files"]],
        ),
        "scope": "Partial public evidence from one selected path. No rename resolution, complete PR review, "
                 "runtime binding, test execution, defect, ownership transfer or publication authority.",
    }
