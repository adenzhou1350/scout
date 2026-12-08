"""Bounded public GitHub context for the scout controller; never executes source."""

from __future__ import annotations

import base64
import binascii
from datetime import datetime
import hashlib
import json
import re
import time
import urllib.error
import urllib.parse
from pathlib import Path

import kimi_scout as scout
from scout_contribution_policy import repository_settings
from scout_public_cache import read_cache
from scout_github_search_cache import SearchCache
from scout_issue_excerpt import (
    issue_evidence, issue_source_path_hints, issue_text_excerpt, issue_traceback_hints, observed_author,
)
from scout_issue_timeline import linked_pr_context, observed_pr_merge
from scout_go_context import go_declaration_anchor
from scout_requested_definition import (
    identifier_absence_observation,
    issue_definition_request,
    requested_definition_inventory,
    requested_member_inventory,
    requested_owner_declaration_observation,
    requested_function_window,
    requested_native_literal_anchor,
    requested_rust_fn_anchor,
)
from scout_source_window import _physical_lines
from scout_symbol_references import (
    NATIVE_SUFFIXES,
    native_invocation_hint_line,
    python_invocation_hint_line,
    reference_cache_limit,
)
from scout_symbol_references import (
    REQUEST as REFERENCE_REQUEST,
)

SNAPSHOT_TTL = 900
# Reuse verified visibility with the snapshot; a fresh controller rechecks it.
PUBLIC_TTL = SNAPSHOT_TTL
API_LIMIT = 1_000_000
TREE_LIMIT = 8_000_000
TREE_RECOVERY_READS = 8
RAW_LIMIT = 1_000_000
CACHE_LIMIT = 20_000_000
SHA = re.compile(r"[0-9a-f]{40}")
CODE_SEARCH_DIRECTORY = re.compile(
    r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}"
    r"(?:/[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}){0,7}"
)


def code_search_directory_matches(path, directory):
    """Keep legacy component names or an exact repository-relative subtree."""
    return (path.startswith(directory + "/") if "/" in directory
            else directory in path.split("/")[:-1])


def _git_blob_id(data):
    return hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()


def _matches_source_blob(raw, blob):
    if not isinstance(raw, str) or "\x00" in raw:
        return False
    try:
        data = raw.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return len(data) <= RAW_LIMIT and _git_blob_id(data) == blob


def _repo(value):
    scout.public_repo(value)
    if len(value) > 256 or any(part in {".", ".."} for part in value.split("/")):
        raise ValueError("invalid public repository")
    return value


def _path(value):
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= 1024
        or any(part in {"", ".", ".."} for part in value.split("/"))
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
        or any(char in value for char in "\\:")
    ):
        raise ValueError("unsafe repository-relative path")
    return value


def _ref(value):
    if (
        not isinstance(value, str)
        or len(value) > 255
        or not re.fullmatch(r"[A-Za-z0-9_./-]+", value)
    ):
        raise ValueError("invalid repository revision")
    _path(value)
    return value


def _sha(value):
    if not isinstance(value, str) or not SHA.fullmatch(value):
        raise ValueError("invalid immutable source revision")
    return value


def _number(value, label="issue number", maximum=1_000_000_000):
    if type(value) is not int or not 1 <= value <= maximum:
        raise ValueError(f"invalid {label}")
    return value


def _text(value):
    return value if isinstance(value, str) else ""


def _test_suite_anchor(lines, hints):
    """A literal JS suite subject is a lexical hint, not passing test evidence.

    Skip imports/incidental mentions. Only a unique, single-line literal suite
    with an exact observed name is eligible; ambiguous/dynamic titles abstain.
    """
    names = list(dict.fromkeys(re.findall(r"[A-Za-z_][A-Za-z0-9_]{2,127}", hints[:2000])))[:32]
    suites = {}
    pattern = re.compile(
        r"^\s*describe(?:\.(?:only|skip))?\(\s*(['\"])([A-Za-z_]\w{2,127})\1\s*,"
    )
    for index, line in enumerate(lines):
        match = pattern.match(line)
        if match and match[2] in names:
            suites.setdefault(match[2], []).append(index)
    for name in names:
        if name in suites:
            return (name, suites[name][0]) if len(suites[name]) == 1 else None
    return None


def _definition_line(lines, hints):
    """Prefer a requested Python/JS declaration to incidental keyword mentions.

    This is a bounded location hint, not coverage or reachability proof.
    Qualified method names take precedence over their enclosing class names.
    """
    hints = hints[:2000]
    names = list(dict.fromkeys(re.findall(r"[A-Za-z_][A-Za-z0-9_]{2,}", hints)))[:32]
    priority = {name: index for index, name in enumerate(names)}
    qualified = set(re.findall(r"\.([A-Za-z_][A-Za-z0-9_]{2,})\b", hints))
    declaration = re.compile(
        r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?"
        r"(?:def|class|function|const|let|var|type|interface|enum)\s+"
        r"([A-Za-z_]\w*)\b"
    )
    matches = []
    for index, line in enumerate(lines):
        match = declaration.match(line)
        if match and match[1] in priority:
            name = match[1]
            matches.append((name not in qualified, priority[name], index))
    # Issue templates can consume the generic 32-word budget before an inline
    # function name. Reuse the syntax-only selector on already-read source:
    # one actual Python function among <=8 observed names, never a URL/fence
    # or a guessed receiver. Keep existing qualified-member precedence.
    inline_names = set(re.findall(r"(?<!`)`([A-Za-z_]\w{2,127})`(?!`)", hints))
    if 1 <= len(inline_names) <= 8 and not any(not item[0] for item in matches):
        inline = requested_function_window(lines, " ".join(sorted(inline_names)))
        if inline is not None:
            return inline["start_line"] - 1
    # Long issue headers can push the exact class past the generic 32-word
    # fallback. Prefer one observed class unless a qualified member matched.
    class_names = set(re.findall(r"\b[A-Z][A-Za-z0-9]{5,127}\b", hints))
    class_matches = [
        index
        for index, line in enumerate(lines)
        if (match := re.match(r"^\s*(?:export\s+)?class\s+([A-Za-z_]\w*)\b", line))
        and match[1] in class_names
    ]
    if len(class_matches) == 1 and not any(not match[0] for match in matches):
        return class_matches[0]
    return min(matches)[2] if matches else None


class IssuePage(list):
    """Filtered issues with pagination exhaustion from the raw API response."""

    def __init__(self, items, *, exhausted):
        super().__init__(items)
        self.exhausted = exhausted


class PublicContext:
    def __init__(self, root, github_auth=False, tree_roots=None, *, related_work_cache=False):
        if type(related_work_cache) is not bool:
            raise ValueError("related_work_cache must be boolean")
        self.cache = Path(root) / "public-cache"
        self.cache.mkdir(parents=True, exist_ok=True)
        self.github_auth = bool(github_auth)
        self._public_until = {}
        self._repository_settings = {}
        self._default_branches = {}
        self.related_search_cache = SearchCache() if related_work_cache else None
        self.tree_roots = tree_roots or {}
        for repo, roots in self.tree_roots.items():
            _repo(repo)
            if not isinstance(roots, list) or not 1 <= len(roots) <= 8:
                raise ValueError("tree_roots needs 1..8 explicit directories")
            for name in roots:
                if "/" in _path(name):
                    raise ValueError("tree_roots must be top-level directories")

    def _read(self, url, limit=API_LIMIT, authenticated=True):
        text = scout.fetch(
            url, limit=limit, github_auth=self.github_auth and authenticated
        )
        # Keep the bound enforceable even with an injected fetch implementation.
        if not isinstance(text, str) or len(text.encode("utf-8")) > limit:
            raise ValueError("public source exceeds read budget")
        return text

    def _json(self, url, limit=API_LIMIT, authenticated=True):
        return json.loads(self._read(url, limit, authenticated))

    def _source_text(self, repo, blob, url):
        """Read the exact blob, with one fallback on raw reset or timeout."""
        try:
            raw = self._read(url, RAW_LIMIT, authenticated=False)
        except (urllib.error.URLError, ConnectionResetError, TimeoutError) as exc:
            reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
            if isinstance(exc, urllib.error.HTTPError) or not isinstance(
                reason, (ConnectionResetError, TimeoutError)
            ):
                raise
        else:
            if not _matches_source_blob(raw, blob):
                raise ValueError("public source blob identity mismatch")
            return raw, "raw"
        value = self._json(
            f"https://api.github.com/repos/{repo}/git/blobs/{blob}",
            RAW_LIMIT * 2 + 4096,
        )
        if (
            not isinstance(value, dict)
            or value.get("sha") != blob
            or value.get("encoding") != "base64"
            or type(value.get("size")) is not int
            or not 0 <= value["size"] <= RAW_LIMIT
            or not isinstance(value.get("content"), str)
            or len(value["content"]) > RAW_LIMIT * 2
        ):
            raise ValueError("invalid public source blob")
        try:
            data = base64.b64decode("".join(value["content"].splitlines()), validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValueError("invalid public source blob") from exc
        if len(data) != value["size"] or _git_blob_id(data) != blob:
            raise ValueError("public source blob identity mismatch")
        return data.decode("utf-8"), "git_blob_api"

    def _public(self, repo):
        repo = _repo(repo)
        now = time.time()
        if self._public_until.get(repo, 0) > now:
            return repo
        # Authentication may provide API quota, but never establishes visibility.
        # GitHub must explicitly mark the repository public before context reads;
        # private repositories accessible to these credentials remain forbidden.
        metadata = self._json(f"https://api.github.com/repos/{repo}")
        if (
            not isinstance(metadata, dict)
            or metadata.get("private") is not False
            or metadata.get("visibility") != "public"
            or _text(metadata.get("full_name", repo)).lower() != repo.lower()
        ):
            raise ValueError("scout refuses non-public repositories")
        self._public_until[repo] = now + PUBLIC_TTL
        self._repository_settings[repo] = repository_settings(repo, metadata)
        self._default_branches[repo] = metadata.get("default_branch")
        return repo

    def observed_repository_settings(self, repo):
        """Return a recent observation without adding an API request for a packet."""
        repo = _repo(repo)
        if time.time() >= self._public_until.get(repo, 0):
            return None
        settings = self._repository_settings.get(repo)
        return dict(settings) if settings is not None else None

    def _cache_path(self, kind, identity):
        key = hashlib.sha256(scout.dumps(identity).encode("utf-8")).hexdigest()
        return self.cache / f"{kind}-{key}.json"

    def _load(self, path):
        try:
            data = read_cache(path, CACHE_LIMIT)
            value = json.loads(data)
            return value if isinstance(value, dict) else None
        except (OSError, ValueError, EOFError):
            return None

    def _cached_blob_source(self, repo, path, blob):
        """Read one indexed immutable body; never scan, fetch or fill caches."""
        index = self._load(self._cache_path("raw-blob", [repo, path, blob]))
        if (not index or index.get("repo") != repo or index.get("path") != path
                or index.get("blob") != blob
                or not isinstance(index.get("commit"), str)
                or SHA.fullmatch(index["commit"]) is None):
            return None, None
        origin = index["commit"]
        url = (f"https://raw.githubusercontent.com/{repo}/{origin}/"
               + urllib.parse.quote(path, safe="/"))
        cached = self._load(self._cache_path("raw", [repo, origin, path]))
        raw = cached.get("text") if cached and cached.get("url") == url else None
        if not _matches_source_blob(raw, blob):
            return None, None
        return raw, origin

    def _remember_blob_source(self, repo, commit, path, blob):
        """Index verified legacy-format raw records with a small reference only."""
        index = {"repo": repo, "path": path, "blob": blob, "commit": commit}
        target = self._cache_path("raw-blob", [repo, path, blob])
        if self._load(target) != index:
            scout.write_json(target, index)

    def _scoped_tree_entries(self, tree_url, root_sha, recovery_slots):
        subtree = self._json(tree_url + root_sha + "?recursive=1", TREE_LIMIT)
        if not isinstance(subtree, dict) or not isinstance(subtree.get("tree"), list):
            raise ValueError("invalid public subtree")
        if not subtree.get("truncated"):
            return subtree["tree"]

        # Discard the partial response. Walk complete directory listings using
        # one shared recovery budget for all configured roots in this snapshot.
        entries, pending = [], [("", root_sha)]
        while pending:
            if next(recovery_slots, None) is None:
                raise ValueError("truncated subtree exceeds recovery budget")
            prefix, sha = pending.pop()
            directory = self._json(tree_url + sha)
            if (not isinstance(directory, dict) or not isinstance(directory.get("tree"), list)
                    or directory.get("truncated")):
                raise ValueError("invalid or truncated subtree directory")
            for item in directory["tree"]:
                if not isinstance(item, dict) or "/" in _path(item.get("path")):
                    raise ValueError("invalid subtree directory entry")
                path = prefix + item["path"]
                if item.get("type") == "tree" and item.get("mode") == "040000":
                    pending.append((path + "/", _sha(item.get("sha"))))
                else:
                    entries.append({**item, "path": path})
        return entries

    def snapshot(self, repo, ref="main"):
        repo, ref = _repo(repo), _ref(ref)
        self._public(repo)
        roots = sorted(set(self.tree_roots.get(repo, [])))
        identity = [repo, ref, roots] if roots else [repo, ref]
        path = self._cache_path("snapshot", identity)
        cached = self._load(path)
        cached_at = cached.get("at") if cached else None
        if type(cached_at) in {int, float} and (
            SHA.fullmatch(ref) or 0 <= time.time() - cached_at < SNAPSHOT_TTL
        ):
            value = cached.get("snapshot")
            if (
                isinstance(value, dict)
                and value.get("repo") == repo
                and isinstance(value.get("files"), list)
                and isinstance(value.get("blobs"), dict)
                and (not roots or value.get("scope_complete") is True)
            ):
                _sha(value.get("commit"))
                if SHA.fullmatch(ref) and value["commit"] != ref:
                    raise ValueError("cached revision does not match requested commit")
                for name in value["files"]:
                    _path(name)
                    _sha(value["blobs"].get(name))
                return value
        encoded = urllib.parse.quote(ref, safe="")
        try:
            commit_data = self._json(
                f"https://api.github.com/repos/{repo}/commits/{encoded}"
            )
        except ValueError as exc:
            if str(exc) not in {"source exceeds read budget", "public source exceeds read budget"}:
                raise
            if SHA.fullmatch(ref):
                compact = self._json(
                    f"https://api.github.com/repos/{repo}/git/commits/{encoded}", limit=300_000
                )
                if not isinstance(compact, dict) or not isinstance(compact.get("tree"), dict):
                    raise ValueError("invalid compact Git commit metadata")
                commit_data = {"sha": compact.get("sha"), "commit": {"tree": compact["tree"]}}
            elif ref == self._default_branches.get(repo):
                # The list omits changed-file patches. Name the observed default
                # branch explicitly in case the repository changes its default.
                commits = self._json(
                    f"https://api.github.com/repos/{repo}/commits?sha={encoded}&per_page=1", limit=300_000
                )
                if not isinstance(commits, list) or len(commits) != 1 or not isinstance(commits[0], dict):
                    raise ValueError("invalid default branch commit list")
                commit_data = commits[0]
            else:
                raise
        commit = _sha(commit_data["sha"])
        if SHA.fullmatch(ref) and commit != ref:
            raise ValueError("resolved revision does not match requested commit")
        tree_sha = _sha(commit_data["commit"]["tree"]["sha"])
        tree_url = f"https://api.github.com/repos/{repo}/git/trees/"
        if roots:
            # Resolve only explicitly configured top-level trees, from a verified
            # root tree. Large monorepo responses need not be fetched or trusted.
            top = self._json(tree_url + tree_sha, TREE_LIMIT)
            if (
                not isinstance(top, dict)
                or not isinstance(top.get("tree"), list)
                or top.get("truncated")
            ):
                raise ValueError("invalid or truncated root tree")
            entries = [
                e
                for e in top["tree"]
                if isinstance(e, dict) and e.get("type") == "blob"
            ]
            directories = {
                e.get("path"): e
                for e in top["tree"]
                if isinstance(e, dict) and e.get("type") == "tree"
            }
            recovery_slots = iter(range(TREE_RECOVERY_READS))
            for name in roots:
                entry = directories.get(name)
                if not entry or entry.get("mode") != "040000":
                    raise ValueError("configured tree root is absent")
                for item in self._scoped_tree_entries(tree_url, _sha(entry.get("sha")), recovery_slots):
                    if isinstance(item, dict) and isinstance(item.get("path"), str):
                        # Validate the relative component before prefixing it.
                        try:
                            relative = _path(item["path"])
                        except ValueError:
                            continue
                        entries.append({**item, "path": name + "/" + relative})
            tree = {"tree": entries, "truncated": True}
        else:
            tree = self._json(tree_url + tree_sha + "?recursive=1", TREE_LIMIT)
        if not isinstance(tree, dict) or not isinstance(tree.get("tree"), list):
            raise ValueError("invalid public repository tree")
        blobs, skipped = {}, 0
        for entry in tree["tree"]:
            if not isinstance(entry, dict) or entry.get("type") != "blob":
                continue
            try:
                name, blob = _path(entry.get("path")), _sha(entry.get("sha"))
                if entry.get("mode", "100644") not in {"100644", "100755"}:
                    raise ValueError("non-regular repository file")
            except ValueError:
                skipped += 1
                continue
            blobs[name] = blob
        value = {
            "repo": repo,
            "commit": commit,
            "files": sorted(blobs),
            "blobs": blobs,
            "truncated": bool(tree.get("truncated", False)),
            "skipped_paths": skipped,
            "tree_roots": roots,
            **({"scope_complete": True} if roots else {}),
        }
        record = {"at": time.time(), "snapshot": value}
        scout.write_json(path, record)
        # A follow-up for the resolved immutable revision reuses this tree.
        if ref != commit:
            alias = [repo, commit, roots] if roots else [repo, commit]
            scout.write_json(self._cache_path("snapshot", alias), record)
        return value

    def source_body(self, repo, commit, path):
        """Read verified pinned bytes as UTF-8, using the same cache as excerpts."""
        repo, commit, path = _repo(repo), _sha(commit), _path(path)
        snapshot = self.snapshot(repo, ref=commit)
        if path not in snapshot["files"]:
            raise ValueError("source path is absent from the public snapshot")
        url = (
            f"https://raw.githubusercontent.com/{repo}/{commit}/"
            + urllib.parse.quote(path, safe="/")
        )
        cache_path = self._cache_path("raw", [repo, commit, path])
        cached = self._load(cache_path)
        raw = cached.get("text") if cached and cached.get("url") == url else None
        blob = snapshot["blobs"][path]
        if not _matches_source_blob(raw, blob):
            raw, origin = self._cached_blob_source(repo, path, blob)
            if raw is None:
                raw, transport = self._source_text(repo, blob, url)
            else:
                transport = "verified_git_blob_cache"
            if "\x00" in raw:
                raise ValueError("binary source is not supported")
            record = {"url": url, "text": raw, "blob": blob, "transport": transport}
            if origin is not None:
                record["source_commit"] = origin
            scout.write_json(cache_path, record)
        elif cached.get("blob") != blob:
            # Upgrade old records only after verifying against the pinned tree.
            scout.write_json(cache_path, {**cached, "blob": blob})
        self._remember_blob_source(repo, commit, path, blob)
        return url, raw

    def source(
        self,
        repo,
        commit,
        path,
        hints="",
        *,
        start=None,
        max_lines=120,
        exact_hint=None,
        request_hints="",
        module_scope=False,
    ):
        repo, commit, path = _repo(repo), _sha(commit), _path(path)
        _number(max_lines, "source line count", 160)
        if start is not None:
            _number(start, "source start line")
        if not isinstance(hints, str):
            raise ValueError("source hints must be text")
        if not isinstance(request_hints, str) or len(request_hints) > 2000:
            raise ValueError("source request hints must be bounded text")
        if (type(module_scope) is not bool or module_scope and (
                start is not None or exact_hint is not None
                or not re.fullmatch(r"definition\([A-Za-z_]\w*\)", request_hints))):
            raise ValueError("module scope needs one explicit unqualified definition")
        if exact_hint is not None and (
            not isinstance(exact_hint, str)
            or not 1 <= len(exact_hint) <= 512
            or any(ord(char) < 32 or ord(char) == 127 for char in exact_hint)
            or start is not None
        ):
            raise ValueError(
                "exact source hint must be a bounded single-line literal without start"
            )
        url, raw = self.source_body(repo, commit, path)
        lines = _physical_lines(raw)
        requested = (
            requested_function_window(lines, request_hints, module_scope=module_scope)
            if start is None and exact_hint is None
            else None
        )
        member_inventory = (
            requested_member_inventory(lines, request_hints)
            if path.endswith(".py") and requested is None and start is None and exact_hint is None
            else None
        )
        owner_observation = (
            requested_owner_declaration_observation(raw, request_hints, url)
            if path.endswith('.py') and requested is None and start is None and exact_hint is None
            else None
        )
        if requested is not None:
            start = requested["start_line"]
        elif member_inventory is not None:
            # Show the declared owner/base names, not an unrelated hint match.
            # Its missing direct member still has no resolved replacement body.
            start = member_inventory["class_line"]
        native_literal = (
            requested_native_literal_anchor(raw, request_hints)
            if path.endswith(NATIVE_SUFFIXES) and start is None and exact_hint is None
            else None
        )
        if native_literal is not None:
            start = native_literal["line"]
        go_anchor = (
            go_declaration_anchor(raw, request_hints)
            if path.endswith(".go") and start is None and exact_hint is None
            else None
        )
        if go_anchor is not None:
            start = go_anchor["line"]
        rust_anchor = (
            requested_rust_fn_anchor(raw, request_hints)
            if path.endswith(".rs") and start is None and exact_hint is None
            else None
        )
        if rust_anchor is not None:
            start = rust_anchor["line"]
        exact_line = next(
            (
                i
                for i, line in enumerate(lines)
                if exact_hint is not None and exact_hint in line
            ),
            None,
        )
        if path.endswith(NATIVE_SUFFIXES) and exact_hint in REFERENCE_REQUEST.findall(
            request_hints
        ):
            invocation = native_invocation_hint_line(raw, exact_hint)
            if invocation is not None:
                exact_line = invocation
        python_reference_line = None
        if path.endswith(".py") and exact_hint in REFERENCE_REQUEST.findall(request_hints):
            python_reference_line = python_invocation_hint_line(raw, exact_hint)
            if python_reference_line is not None:
                exact_line = python_reference_line
        if exact_line is not None:
            offset = max(0, exact_line - min(30, max_lines // 4))
            start = min(offset, max(0, len(lines) - max_lines)) + 1
        if start is not None and start > max(1, len(lines)):
            raise ValueError("source start line is beyond end of file")
        suite = None
        if start is None and exact_hint is None and path.endswith(
            (".test.ts", ".test.tsx", ".test.js", ".test.jsx", ".spec.ts", ".spec.tsx", ".spec.js", ".spec.jsx")
        ):
            suite = _test_suite_anchor(lines, hints)
            if suite is not None:
                start = suite[1] + 1
        if start is None:
            definition = _definition_line(lines, hints)
            if definition is not None:
                offset = max(0, definition - min(30, max_lines // 4))
                start = min(offset, max(0, len(lines) - max_lines)) + 1
        if start is None:
            words = list(
                dict.fromkeys(
                    re.findall(r"[A-Za-z_][A-Za-z0-9_]{2,}", hints[:2000].lower())
                )
            )[:16]
            scores = [sum(word in line.lower() for word in words) for line in lines]
            best = max(range(len(lines)), key=lambda i: scores[i]) if lines else 0
            offset = (
                max(0, best - min(30, max_lines // 4))
                if words and scores and max(scores)
                else 0
            )
            start = min(offset, max(0, len(lines) - max_lines)) + 1
        end = min(len(lines), start - 1 + max_lines)
        if requested is not None:
            end = min(end, requested["end_line"])
        numbered = "\n".join(f"{i + 1}: {lines[i]}" for i in range(start - 1, end))
        evidence = scout.evidence(url, numbered, 9000)
        evidence.update(
            start_line=start,
            end_line=start - 1 + len(_physical_lines(evidence["text"])),
            total_lines=len(lines),
            truncated=evidence["truncated"] or start > 1 or end < len(lines),
        )
        if suite is not None:
            evidence["test_suite_anchor"] = {
                "subject": suite[0], "line": suite[1] + 1,
                "scope": "Literal suite-title match only; not execution, complete coverage or a passing verdict.",
            }
        if python_reference_line is not None:
            evidence["python_reference_anchor"] = {
                "line": python_reference_line + 1,
                "kind": "call_expression",
                "scope": "Syntactic terminal-name call match only; not resolved binding, runtime reachability or exhaustive callers.",
            }
        absent = identifier_absence_observation(raw, request_hints, url)
        if absent:
            evidence["requested_identifier_absence"] = absent
        elif owner_observation is not None:
            evidence['requested_owner_declaration'] = owner_observation
        if exact_hint is not None:
            evidence["exact_hint"] = exact_hint
            evidence["exact_hint_matched"] = exact_hint in evidence["text"]
            if path.endswith(".py"):
                inventory = requested_definition_inventory(
                    lines, request_hints, exact_hint
                )
                if inventory is not None:
                    evidence["definition_inventory"] = inventory
        if requested is not None:
            evidence["requested_definition"] = requested
            evidence["requested_definition_complete"] = (
                end == requested["end_line"] and evidence["text"] == numbered
            )
        if member_inventory is not None:
            evidence["requested_member_inventory"] = member_inventory
        if native_literal is not None:
            evidence["requested_native_literal"] = native_literal
        if rust_anchor is not None:
            evidence["requested_rust_fn_literal"] = rust_anchor
        if go_anchor is not None:
            evidence["go_declaration_anchor"] = go_anchor
        return evidence

    def cached_source_text(self, repo, commit, path):
        """Read a bounded existing pinned source cache; never fill it or fetch."""
        repo, commit, path = _repo(repo), _sha(commit), _path(path)
        url = (
            f"https://raw.githubusercontent.com/{repo}/{commit}/"
            + urllib.parse.quote(path, safe="/")
        )
        cached = self._load(self._cache_path("raw", [repo, commit, path]))
        matching = cached if cached and cached.get("url") == url else {}
        raw = matching.get("text")
        blob = matching.get("blob")
        verified = (isinstance(blob, str) and SHA.fullmatch(blob)
                    and _matches_source_blob(raw, blob))
        if not verified:
            # On a cache miss or legacy record, the already-cached immutable
            # tree can supply the expected blob without a fetch or a write.
            roots = sorted(set(self.tree_roots.get(repo, [])))
            identity = [repo, commit, roots] if roots else [repo, commit]
            record = self._load(self._cache_path("snapshot", identity))
            snapshot = record.get("snapshot") if record else None
            if (isinstance(snapshot, dict) and snapshot.get("repo") == repo
                    and snapshot.get("commit") == commit
                    and isinstance(snapshot.get("blobs"), dict)):
                blob = snapshot["blobs"].get(path) if path in snapshot.get("files", []) else None
                if isinstance(blob, str) and SHA.fullmatch(blob):
                    if not _matches_source_blob(raw, blob):
                        raw, _ = self._cached_blob_source(repo, path, blob)
                else:
                    raw = None
            elif "blob" in matching:
                raw = None
            # Keep URL-keyed legacy reads when no immutable tree was retained.
        return (
            raw if isinstance(raw, str) and len(raw.encode("utf-8")) <= reference_cache_limit(path) else None
        )

    def issue_page(self, repo, page=1, *, sort="updated", labels=(), search_issues=False,
                   updated_before=None):
        if sort not in ("updated", "created"):
            raise ValueError("issue sort must be updated or created")
        if (not isinstance(labels, (list, tuple)) or len(labels) > 16
                or any(not isinstance(label, str) or not label.strip()
                       or label != label.strip() or len(label) > 80 or "," in label
                       for label in labels)
                or len(set(labels)) != len(labels)):
            raise ValueError("issue labels need unique literal names without commas")
        repo = _repo(repo)
        _number(page, "issue page", 10000)
        if type(search_issues) is not bool or search_issues and (labels or page > 10):
            raise ValueError("issue-only search needs an unfiltered page from 1 to 10")
        if updated_before is not None:
            if (not search_issues or sort != "updated" or not isinstance(updated_before, str)
                    or re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", updated_before) is None):
                raise ValueError("issue time boundary needs updated issue-only search and a UTC timestamp")
            datetime.strptime(updated_before, "%Y-%m-%dT%H:%M:%SZ")
        self._public(repo)
        params = {
            "state": "open",
            "sort": sort,
            "direction": "desc",
            "per_page": 30,
            "page": page,
        }
        if labels:
            params["labels"] = ",".join(labels)
        if search_issues:
            # A busy PR queue can occupy all ten repository-list pages before
            # an eligible report. Keep the same page/count bounds, for issues.
            search_query = f"repo:{repo} is:issue is:open"
            if updated_before is not None:
                search_query += f" updated:<={updated_before[:-1]}+00:00"
            query = urllib.parse.urlencode({
                "q": search_query, "sort": sort,
                "order": "desc", "per_page": 30, "page": page,
            })
            found = self._json(f"https://api.github.com/search/issues?{query}")
            if not isinstance(found, dict) or found.get("incomplete_results") is not False:
                raise ValueError("incomplete public issue search")
            items = found.get("items")
        else:
            query = urllib.parse.urlencode(params)
            items = self._json(f"https://api.github.com/repos/{repo}/issues?{query}")
        if not isinstance(items, list):
            raise ValueError("invalid public issue page")
        # GitHub includes pull requests in this endpoint. A page containing only
        # filtered records is still a page; later pages may contain real issues.
        result = IssuePage([], exhausted=not items)
        for item in items[:30]:
            if (
                not isinstance(item, dict)
                or "pull_request" in item
                or item.get("state", "open") != "open"
            ):
                continue
            number = _number(item.get("number"))
            title, body = _text(item.get("title")), _text(item.get("body"))
            labels = item.get("labels", [])
            if not isinstance(labels, list):
                labels = []
            result.append(
                {
                    "number": number,
                    "title": title[:500],
                    "body": issue_text_excerpt(body, 5000),
                    "source_path_hints": issue_source_path_hints(body),
                    "source_traceback_hints": issue_traceback_hints(body),
                    **({
                        "source_tail_path_hints": issue_source_path_hints(body[-5000:]),
                        "source_tail_definition_hint": issue_definition_request(body[-5000:]),
                    } if len(body) > 16000 else {}),
                    "updated_at": _text(item.get("updated_at")),
                    "state": "open",
                    "labels": [
                        label["name"]
                        for label in labels[:32]
                        if isinstance(label, dict)
                        and isinstance(label.get("name"), str)
                    ],
                    "html_url": f"https://github.com/{repo}/issues/{number}",
                    "truncated": len(title) > 500 or len(body) > 5000,
                    **observed_author(item),
                }
            )
        return result

    def issue_linked_pr_context(self, repo, number):
        """Bounded related work and embedded comments, no recursive fetches."""
        return linked_pr_context(self, repo, number)

    def issue_sources(self, repo, number):
        repo, number = _repo(repo), _number(number)
        self._public(repo)
        api = f"https://api.github.com/repos/{repo}/issues/{number}"
        item = self._json(api)
        if not isinstance(item, dict) or item.get("number") != number:
            raise ValueError("issue response does not match requested issue")
        kind = "pull" if "pull_request" in item else "issues"
        url = f"https://github.com/{repo}/{kind}/{number}"
        result = [
            issue_evidence(url, _text(item.get("title")), _text(item.get("body")))
        ]
        result[0].update(observed_author(item))
        count = item.get("comments")
        # A later ownership claim or maintainer decision can supersede the
        # report. Spend the same one bounded GET / three-comment text budget
        # on the last page implied by the observed count, not always page 1.
        # This is a partial sample, not guaranteed fresh or exhaustive.
        page = (count + 2) // 3 if type(count) is int and count > 0 else 1
        comments = []
        if type(count) is not int or count != 0:
            comments = self._json(api + f"/comments?per_page=3&page={page}", 300_000)
            if not isinstance(comments, list):
                raise ValueError("invalid issue comments")
        # Keep lifecycle facts from the GET already performed. An old report
        # body can remain unchanged after a fix; closed is not itself proof
        # that this target revision is fixed or that a linked PR was merged.
        state = item.get("state")
        reason = item.get("state_reason")
        result[0].update(
            observed_report_kind="pull_request" if kind == "pull" else "issue",
            observed_report_updated_at=_text(item.get("updated_at")),
            observed_report_state=state if state in ("open", "closed") else "unknown",
            observed_report_state_reason=reason
            if reason in ("completed", "not_planned", "reopened", "duplicate")
            else None,
            lifecycle_observed_at=time.time(),
            lifecycle_scope="Report state only, not fix, merge, release inclusion or regression proof.",
        )
        for comment in comments[:3]:
            comment_id = _number(comment.get("id"), "comment id", 10**18)
            source = scout.evidence(
                f"{url}#issuecomment-{comment_id}", _text(comment.get("body")), 1200
            )
            source.update(text=issue_text_excerpt(_text(comment.get("body")), 1200), issue_excerpt="head-tail")
            source.update(observed_author(comment))
            result.append(source)
        result[0]["comments_selection"] = "last_page_from_observed_count"
        result[0]["comments_page"] = page
        result[0]["comments_truncated"] = (
            type(count) is not int
            or count != len(result) - 1
            or page > 1
            or len(comments) > 3
        )
        if kind == "issues":
            linked = self.issue_linked_pr_context(repo, number)
            result[0]["linked_pr_lookup"] = {k: v for k, v in linked.items() if k != "sources"}
            known = {source["url"] for source in result}
            result.extend(source for source in linked["sources"] if source["url"] not in known)
        return result

    def issue_pr_context(self, repo, number, *, behavior_terms=()):
        """One cached, bounded PR-body search for an observed issue number.

        Two grounded behavior literals can replace the number-only query, so
        an older repair need not reference a newer report. Literal matches and
        explicit references remain separate, neither a duplicate verdict.
        No pagination, source execution or inference of merge/CI status.
        """
        repo, number = _repo(repo), _number(number)
        if (not isinstance(behavior_terms, (tuple, list))
                or (behavior_terms and (
                    len(behavior_terms) != 2
                    or any(not isinstance(term, str)
                           or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{2,63}", term)
                           or '_' not in term for term in behavior_terms)
                    or len(set(behavior_terms)) != 2))):
            raise ValueError("behavior terms require two distinct code identifiers")
        behavior_terms = tuple(behavior_terms)
        self._public(repo)
        query_text = (
            f"repo:{repo} is:pr in:title,body "
            + ' '.join('"' + term + '"' for term in behavior_terms)
            if behavior_terms else f"repo:{repo} is:pr in:body {number}"
        )
        cache = (self._cache_path("issue-pr-behavior", [repo, number, behavior_terms])
                 if behavior_terms else self._cache_path("issue-pr", [repo, number]))
        record = self._load(cache)
        def valid_search(found):
            return (
                isinstance(found, dict)
                and isinstance(found.get("items"), list)
                and type(found.get("total_count")) is int
                and found["total_count"] >= len(found["items"])
                and type(found.get("incomplete_results")) is bool
            )

        if (
            not record
            or type(record.get("at")) not in (int, float)
            or not 0 <= time.time() - record["at"] < SNAPSHOT_TTL
            or not valid_search(record.get("found"))
        ):
            query = urllib.parse.urlencode(
                {"q": query_text, "per_page": 5,
                 **({} if behavior_terms else {"sort": "updated"})}
            )
            found = self._json(
                f"https://api.github.com/search/issues?{query}", limit=300_000
            )
            if not valid_search(found):
                raise ValueError("invalid issue PR search")
            record = {"at": time.time(), "found": found}
            scout.write_json(cache, record)
        found = record.get("found")
        reference = re.compile(
            rf"https://github\.com/{re.escape(repo)}/issues/{number}(?![0-9A-Za-z_/])"
            rf"|(?<![\w/#])#{number}(?![0-9A-Za-z_])"
        )
        result = []
        for item in found["items"][:5]:
            if not isinstance(item, dict):
                continue
            pr = item.get("number")
            link = item.get("pull_request")
            body = item.get("body")
            title = item.get("title")
            if (
                type(pr) is not int or not 1 <= pr <= 1_000_000_000
                or not isinstance(link, dict)
                or link.get("url") != f"https://api.github.com/repos/{repo}/pulls/{pr}"
                or item.get("html_url") != f"https://github.com/{repo}/pull/{pr}"
                or item.get("repository_url") != f"https://api.github.com/repos/{repo}"
                or not isinstance(body, str) or not isinstance(title, str)
                or item.get("state") not in ("open", "closed")
            ):
                continue
            match = reference.search(body)
            if behavior_terms:
                content = title + '\n' + body
                if not all(re.search(r'(?<![A-Za-z0-9_])' + re.escape(term)
                                     + r'(?![A-Za-z0-9_])', content)
                           for term in behavior_terms):
                    continue
            elif match is None:
                continue  # A bare digit substring is not an issue reference.
            source = issue_evidence(item["html_url"], title, body, limit=2200)
            source.update(observed_author(item))
            source.update(
                is_pr=True, search_exhaustive=False, search_query=query_text,
                observed_pr_state=item["state"],
            )
            source.update(observed_pr_merge(link))
            if match is not None:
                source.update(referenced_issue=number, reference_literal=match[0])
            if behavior_terms:
                source['matched_behavior_terms'] = list(behavior_terms)
            result.append(source)
        return {
            "sources": result,
            "query": query_text,
            "status": "PARTIAL_SEARCH",
            "search_exhaustive": False,
            "incomplete_results": found.get("incomplete_results"),
            "total_count": found.get("total_count"),
            "returned_items": len(found["items"][:5]),
            "verified_reference_count": sum('reference_literal' in s for s in result),
            **({"behavior_terms": list(behavior_terms),
                "related_candidate_count": len(result)} if behavior_terms else {}),
            "scope": (
                "Behavior literals identify related PR candidates, not verified issue references or coverage. "
                "An older PR need not cite this report. At most five hits are inspected. "
                "Not a fix/merge verdict or proof that empty results exclude existing work."
                if behavior_terms else
                "total_count and returned_items count raw numeric search hits, not verified issue references. verified_reference_count counts the accepted explicit-reference sources. At most five hits are inspected. Neither a fix/merge verdict nor proof that an empty sample excludes existing work."
            ),
        }

    def code_search_paths(self, repo, snapshot, symbol, *, deprioritize=(), import_module=None, directory=None,
                          prefer_native_source=False, hint_limit=2):
        """Current-index path hints intersected with a pinned tree, not evidence.

        At most one API query returning five hints. Search is not commit-pinned
        or exhaustive. source() must read the selected immutable revision and
        the caller must confirm the requested literal in the returned window.
        Prefer unseen implementation files within the same five cached hints;
        retain already supplied files as fallback, without another query.
        An optional verified Python import-module literal narrows this one
        query and has its own cache identity. It is not resolved ownership;
        relative imports and unindexed callers can be missed, with no fallback.
        An optional directory name or repository-relative path filters the same five hints before
        ranking. It does not request another page or prove directory coverage.
        An explicit C++ implementation request can prefer C-family source
        suffixes over headers/Python within those same hints. Filename ranking
        does not distinguish a definition from a binding or forward declaration.
        hint_limit exposes at most five existing hints, not additional source
        reads or queries. The default remains two paths.
        """
        repo = _repo(repo)
        if not isinstance(snapshot, dict):
            raise ValueError("invalid bounded code search")
        commit = _sha(snapshot.get("commit"))
        if (
            not isinstance(symbol, str)
            or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]{3,127}", symbol)
            or not isinstance(snapshot.get("files"), list)
        ):
            raise ValueError("invalid bounded code search")
        if import_module is not None and (
            not isinstance(import_module, str) or len(import_module) > 96
            or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+", import_module)
        ):
            raise ValueError("invalid Python import-module hint")
        if directory is not None and (
            not isinstance(directory, str) or not CODE_SEARCH_DIRECTORY.fullmatch(directory)
        ):
            raise ValueError("invalid code search directory")
        if type(prefer_native_source) is not bool:
            raise ValueError("native source preference must be a boolean")
        if type(hint_limit) is not int or not 1 <= hint_limit <= 5:
            raise ValueError("code search hint limit must be 1..5")
        self._public(repo)
        identity = [repo, commit, symbol]
        if import_module is not None:
            identity.append({"python_import_module": import_module})
        cache = self._cache_path("code-search", identity)
        record = self._load(cache)
        if (
            not record
            or type(record.get("at")) not in (int, float)
            or not 0 <= time.time() - record["at"] < SNAPSHOT_TTL
            or not isinstance(record.get("paths"), list)
            or len(record["paths"]) > 5
            or any(not isinstance(path, str) for path in record["paths"])
        ):
            terms = f'repo:{repo} in:file "{symbol}"'
            if import_module is not None:
                terms += f' "{import_module}"'
            query = urllib.parse.urlencode({"q": terms, "per_page": 5})
            found = self._json(
                f"https://api.github.com/search/code?{query}", limit=250000
            )
            if not isinstance(found, dict) or not isinstance(found.get("items"), list):
                raise ValueError("invalid public code search")
            items = []
            for item in found["items"][:5]:
                if not isinstance(item, dict):
                    continue
                repository = item.get("repository")
                if (
                    not isinstance(repository, dict)
                    or str(repository.get("full_name", "")).casefold()
                    != repo.casefold()
                    or repository.get("private") is not False
                ):
                    continue
                try:
                    path = _path(item.get("path"))
                except ValueError:
                    continue
                items.append(path)
            record = {"at": time.time(), "paths": items}
            scout.write_json(cache, record)
        paths = list(
            dict.fromkeys(
                path
                for path in record.get("paths", [])
                if isinstance(path, str) and path in snapshot["files"]
                and (directory is None or code_search_directory_matches(path, directory))
            )
        )

        # Prefer implementation hints to their tests; neither is a definition.
        def is_test(path):
            return (
                any(
                    part in {"test", "tests", "testing", "__tests__"}
                    for part in path.lower().split("/")
                )
                or re.search(r"(?:^test_|[._]test[._-])", path.rsplit("/", 1)[-1])
                is not None
            )

        def source_kind(path):
            if not prefer_native_source:
                return 0
            suffix = Path(path).suffix.lower()
            if suffix in {".c", ".cc", ".cpp", ".cxx", ".cu"}:
                return 0
            return 1 if suffix in NATIVE_SUFFIXES else 2

        return sorted(paths, key=lambda path: (is_test(path), source_kind(path), path in deprioritize))[:hint_limit]

    def duplicate_sources(self, repo, title, *, pull_requests_only=False):
        """Bounded related work; opt in to reserving search slots for PRs.

        Both modes retain the same two-request/five-hit limits. PR-only mode
        preserves that scope in fallback and validates returned PR identities;
        it is not an exhaustive search or a fix/merge/duplicate verdict.
        """
        repo = _repo(repo)
        if type(pull_requests_only) is not bool:
            raise ValueError("pull_requests_only must be boolean")
        if not isinstance(title, str):
            raise ValueError("duplicate query title must be text")
        words = list(dict.fromkeys(re.findall(r"\w+", title[:1000])))[:6]
        if not words:
            return []
        self._public(repo)
        # Quoted words cannot inject GitHub search operators or change scope.
        # A source-derived standalone identifier fits below the existing six-
        # word budget. Truncating it changes the name rather than the prose.
        identifier = (words[0] if len(words) == 1 and title.strip() == words[0]
                      and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,126}", words[0])
                      else None)
        terms = ('"' + identifier + '"' if identifier else
                 " ".join('"' + word[:32] + '"' for word in words))
        # Incidental prose is conjunctive. An empty/issue-only sample can hide
        # an existing fix with a different title. Spend at most one fallback.
        identifiers = re.findall(r"[A-Za-z_][A-Za-z0-9_]{2,}", title[:1000])
        anchor = next((word for word in identifiers if
                       "_" in word.strip("_") or
                       re.search(r"[a-z][A-Z]|[A-Z]{2}[a-z]|[A-Za-z][0-9]", word)), None)
        fallback_words = words[:2]
        if identifiers and any(not word.isascii() for word in words):
            fallback_words = list(dict.fromkeys(identifiers))[:2]
        fallback = terms if identifier else '"' + anchor[:32] + '"' if anchor else " ".join(
            '"' + word[:32] + '"' for word in fallback_words
        )
        # A PR may spell a class as prose ("UNIX socket listener") rather
        # than its identifier. Keep the exact spelling in the same fallback;
        # the grouped alternative adds no request or duplicate verdict.
        if anchor and re.fullmatch(r"[A-Z][A-Za-z]{2,31}", anchor):
            spaced = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", anchor)
            spaced = re.sub(r"([a-z])([A-Z])", r"\1 \2", spaced)
            parts = spaced.split()
            if 2 <= len(parts) <= 6 and all(len(part) >= 2 for part in parts):
                fallback = f'("{anchor}" OR "{spaced}")'
        # A missing method has no visible declaration for source_duplicate_title
        # to select. Keep a single explicit unqualified name() from the title
        # with its distinctive anchor, instead of returning five unrelated
        # class-wide PRs. Both remain quoted lexical hints, not owner resolution.
        calls = set(re.findall(
            r"(?<![\w.])([A-Za-z_][A-Za-z0-9_]{2,31})[ \t]*\([ \t]*\)",
            title[:1000],
        ))
        if anchor and len(calls) == 1 and anchor not in calls:
            fallback += ' "' + next(iter(calls)) + '"'
        pr_scope = " is:pr" if pull_requests_only else ""
        query_text = f"repo:{repo}{pr_scope} in:title,body {terms}"
        result = []
        for attempt in range(2):
            # This is a relevance lookup, not an activity feed. Recent comments
            # or CI updates on loosely related PRs must not determine which five
            # candidates are shown. Omit sort to use GitHub's best-match order;
            # source comparison and a fresh owner review are still required.
            fetch = lambda: self._duplicate_search_hits(repo, query_text, pull_requests_only)
            hits = (self.related_search_cache.get((repo, pull_requests_only, query_text), fetch)
                    if self.related_search_cache is not None else fetch())
            known = {source["url"] for source in result}
            for source in hits:
                if source["url"] not in known:
                    result.append(source)
                    known.add(source["url"])
            if attempt or any(source["is_pr"] for source in hits):
                break
            # Preserve the report; look for a differently titled PR rather than
            # merely returning the same issue again. Empty samples stay broader.
            scope = " is:pr" if pull_requests_only or hits else ""
            next_query = f"repo:{repo}{scope} in:title,body {fallback}"
            if next_query == query_text:
                break
            query_text = next_query
        return sorted(result, key=lambda source: not source["is_pr"])[:5]

    def _duplicate_search_hits(self, repo, query_text, pull_requests_only):
        """One normalized bounded response; cache only after identity checks."""
        repository_url = f"https://api.github.com/repos/{repo}"
        query = urllib.parse.urlencode(
            {"q": query_text, "per_page": 5}
        )
        found = self._json(f"https://api.github.com/search/issues?{query}")
        if not isinstance(found, dict) or not isinstance(found.get("items"), list):
            raise ValueError("invalid public duplicate search")
        observed_at = time.time()
        hits = []
        for item in found["items"][:5]:
            if (
                not isinstance(item, dict)
                or _text(item.get("repository_url", repository_url)).lower()
                != repository_url.lower()
            ):
                continue
            number = _number(item.get("number"))
            is_pr = isinstance(item.get("pull_request"), dict)
            if pull_requests_only and (
                not is_pr
                or item["pull_request"].get("url")
                != f"https://api.github.com/repos/{repo}/pulls/{number}"
                or item.get("html_url")
                != f"https://github.com/{repo}/pull/{number}"
                or item.get("repository_url") != repository_url
            ):
                continue
            if " is:pr " in query_text and not is_pr:
                continue
            kind = "pull" if is_pr else "issues"
            evidence = scout.evidence(
                f"https://github.com/{repo}/{kind}/{number}",
                _text(item.get("title")) + "\n" + _text(item.get("body")),
                1800,
            )
            evidence.update(is_pr=is_pr, search_exhaustive=False,
                            search_query=query_text)
            # Keep the search observation that otherwise disappears when
            # only title/body survives. Closed is not a fixed/merged verdict:
            # retain the report and require current-source comparison.
            state, reason = item.get("state"), item.get("state_reason")
            evidence.update(
                observed_report_kind="pull_request" if is_pr else "issue",
                observed_report_state=state if state in ("open", "closed") else "unknown",
                observed_report_state_reason=reason
                if not is_pr and reason in ("completed", "not_planned", "reopened", "duplicate")
                else None,
                lifecycle_observed_at=observed_at,
                lifecycle_scope=(
                    "Search-result observation only; closed does not prove "
                    "a fix or merge. Check linked work and current source."
                ),
            )
            hits.append(evidence)
        return hits
