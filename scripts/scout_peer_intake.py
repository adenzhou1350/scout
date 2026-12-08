"""Bounded public PR supply for an explicitly enabled repository frontier."""
import re

from scout_issue_excerpt import observed_author
from scout_peer_source import read_peer_source
from scout_pr_revision import _path, _sha


class PeerRevisionChanged(ValueError):
    """A sampled mutable PR has moved; discard that sample, not its new head."""


class PeerComparisonUnavailable(ValueError):
    """A bounded partial comparison cannot prove this path changed."""


def _changed_window(patch, path):
    """Prefer an edited statement over import-only prefixes; not a bug score.

    Inspect a bounded patch prefix, keeping old/new cursors separate. A valid
    first hunk remains the fallback for import/preprocessor-only repairs.
    """
    if not isinstance(patch, str):
        return None
    candidates = []
    current = None
    for line in patch[:20_000].splitlines()[:1000]:
        match = re.match(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", line)
        if match:
            old, new = int(match[1]), int(match[3])
            current = [old, new, old + int(match[2] or 1), new + int(match[4] or 1)]
            candidates.append((0, max(1, old - 8), max(1, new - 8)))
            continue
        if current is None or line.startswith("\\ No newline"):
            continue
        prefix, content = line[:1], line[1:].strip()
        if prefix not in {" ", "+", "-"}:
            current = None
            continue
        old, new, old_end, new_end = current
        next_old = old + (prefix != "+")
        next_new = new + (prefix != "-")
        if next_old > old_end or next_new > new_end:
            current = None
            continue
        trivia = (not content or content.startswith(("from ", "import ", "//", "/*", "* ", "#include"))
                  or (path.endswith(".py") and content.startswith(("#", '"""', "'''")))
                  or (re.fullmatch(r"[A-Za-z_]\w*(?:\s+as\s+[A-Za-z_]\w*)?,?", content)
                      and content not in {"break", "continue", "pass", "return", "raise", "yield"})
                  or content in {"(", ")", "),", "[", "]", "],", "{", "}", "},"})
        if prefix in {"+", "-"} and not trivia:
            candidates.append((1, max(1, old - 8), max(1, new - 8)))
        current[:2] = [next_old, next_new]
    if not candidates:
        return None
    # Stable first occurrence within each evidence class; no preference for a
    # larger patch, model confidence, number of leads or historical outcomes.
    return max(candidates, key=lambda choice: choice[0])


def pull_page(context, repo, page):
    """One recent open page, no source reads or automatic ownership assignment."""
    if type(page) is not int or not 1 <= page <= 3:
        raise ValueError("peer PR page must be 1..3")
    repo = context._public(repo)
    rows = context._json(f"https://api.github.com/repos/{repo}/pulls?state=open&sort=updated&direction=desc&per_page=30&page={page}",
                         limit=1_500_000)
    if not isinstance(rows, list) or len(rows) > 30:
        raise ValueError("invalid bounded peer PR page")
    result = []
    for row in rows:
        if not isinstance(row, dict) or type(row.get("number")) is not int or not 1 <= row["number"] <= 1_000_000_000:
            raise ValueError("invalid peer PR number")
        if row.get("html_url") != f"https://github.com/{repo}/pull/{row['number']}":
            raise ValueError("mismatched peer PR URL")
        if row.get("state") != "open" or row.get("draft") is not False:
            continue
        author = observed_author(row).get("observed_author_login")
        if author is None:
            continue  # Deleted/malformed author remains unknown, not ours.
        title = row.get("title")
        labels = row.get("labels")
        if not isinstance(title, str) or not isinstance(labels, list):
            raise ValueError("invalid peer PR title/labels")
        head = row.get("head")
        if not isinstance(head, dict):
            raise ValueError("missing peer PR head")
        result.append({"number": row["number"], "title": title[:500],
                       "author_login": author, "head_commit": _sha(head.get("sha")),
                       "labels": [x["name"] for x in labels[:32]
                                  if isinstance(x, dict) and isinstance(x.get("name"), str)]})
    return {"items": result, "exhausted": not rows}


def capture_focused_change(context, repo, item, source_prefixes):
    """Observe one actual changed implementation path, then verify its pair.

    Only the first files page is sampled. Missing scope in that page is unknown,
    never an exhaustive no-change verdict; a later head may be revisited.
    """
    repo = context._public(repo)
    number = item["number"]
    if type(number) is not int or not 1 <= number <= 1_000_000_000:
        raise ValueError("invalid peer PR number")
    expected = _sha(item["head_commit"])
    metadata = context._json(f"https://api.github.com/repos/{repo}/pulls/{number}", limit=300_000)
    if (not isinstance(metadata, dict) or metadata.get("number") != number
            or metadata.get("html_url") != f"https://github.com/{repo}/pull/{number}"):
        raise ValueError("invalid peer PR metadata")
    if (metadata.get("state") != "open" or metadata.get("draft") is not False
            or not isinstance(metadata.get("head"), dict) or metadata["head"].get("sha") != expected):
        raise PeerRevisionChanged("peer PR closed or changed since page observation")
    files = context._json(f"https://api.github.com/repos/{repo}/pulls/{number}/files?per_page=100&page=1",
                          limit=1_000_000)
    if not isinstance(files, list) or len(files) > 100:
        raise ValueError("invalid bounded peer PR files page")
    choices = []
    for row in files:
        if not isinstance(row, dict):
            raise ValueError("invalid peer PR file")
        path = _path(row.get("filename"))
        if (row.get("status") == "removed" or not path.endswith((".py", ".cpp", ".cu", ".cuh", ".h"))
                or not any(path.startswith(prefix) for prefix in source_prefixes)):
            continue
        patch = row.get("patch")
        window = _changed_window(patch, path)
        if window is not None:
            rank, old_start, new_start = window
            choices.append((-rank, path, old_start, new_start))
    if not choices:
        return None
    rank, path, old_start, new_start = sorted(choices)[0]
    capture = read_peer_source(context, repo, number, path, source_prefixes=source_prefixes,
                               max_lines=100, head_start=new_start, merge_base_start=old_start)
    if capture["head_commit"] != expected or capture["author_login"] != item["author_login"]:
        raise PeerRevisionChanged("peer PR identity changed since page observation")
    if capture["state_observed"] != "open":
        raise PeerRevisionChanged("peer PR closed during source capture")
    if (capture["changed_file_membership_observed"] is False
            and capture.get("comparison", {}).get("comparison_acquisition")
            == "selected_file_after_compare_budget"):
        raise PeerComparisonUnavailable("partial comparison has no verified path change")
    if capture["changed_file_membership_observed"] is not True:
        raise ValueError("peer PR comparison cannot admit this revision")
    capture["window_selection"] = {
        "policy": "edited-statement-first-v1",
        "kind": "edited_statement" if rank == -1 else "first_hunk_fallback",
        "merge_base_start": old_start, "head_start": new_start,
        "scope": "Bounded patch-prefix retrieval heuristic, not semantic importance or defect evidence.",
    }
    return capture
