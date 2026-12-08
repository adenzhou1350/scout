"""Read-only delivery admission; source inspection is not execution or qualification."""

from __future__ import annotations

import ast
import copy
import hashlib
import json
import os
import re
import sqlite3
import stat
from collections import deque
from pathlib import Path
from urllib.parse import urlsplit

import kimi_scout as scout
from scout_publication_context import owner_deferral_context

SOURCE_LIMIT = 100_000
CACHE_LIMIT = 1_000_000
CODE_SUFFIXES = (
    ".py", ".pyi", ".go", ".rs", ".cu", ".cuh", ".hip", ".c", ".cc",
    ".cpp", ".cxx", ".h", ".hpp", ".hxx", ".ts", ".tsx", ".js",
    ".jsx", ".mjs", ".cjs",
)
OWNER_LANGUAGE_SUFFIXES = {
    "python": (".py",),
    "go": (".go",),
    "rust": (".rs",),
    "typescript": (".ts", ".tsx"),
    "javascript": (".js", ".jsx", ".mjs", ".cjs"),
    "cpp": (".cpp", ".cc", ".cxx", ".hpp", ".hxx", ".h"),
}
# Explicit Python 3.10 top-level stdlib names, not the controller interpreter's
# sys.stdlib_module_names (which would admit newer modules such as tomllib).
# Platform-specific modules and newer APIs within these modules still need the
# isolated runtime check. This compatibility filter is NOT a security sandbox.
STDLIB_310 = frozenset(
    """__future__ _thread abc aifc argparse array ast asynchat asyncio asyncore
    atexit audioop base64 bdb binascii bisect builtins bz2 cProfile calendar cgi
    cgitb chunk cmath cmd code codecs codeop collections colorsys compileall
    concurrent configparser contextlib contextvars copy copyreg crypt csv ctypes
    curses dataclasses datetime dbm decimal difflib dis distutils doctest email
    encodings ensurepip enum errno faulthandler fcntl filecmp fileinput fnmatch
    fractions ftplib functools gc getopt getpass gettext glob graphlib grp gzip
    hashlib heapq hmac html http imaplib imghdr imp importlib inspect io ipaddress
    itertools json keyword lib2to3 linecache locale logging lzma mailbox mailcap
    marshal math mimetypes mmap modulefinder msilib msvcrt multiprocessing netrc
    nis nntplib numbers operator optparse os ossaudiodev pathlib pdb pickle
    pickletools pipes pkgutil platform plistlib poplib posix posixpath pprint
    profile pstats pty pwd py_compile pyclbr pydoc queue quopri random re readline
    reprlib resource rlcompleter runpy sched secrets select selectors shelve shlex
    shutil signal site smtpd smtplib sndhdr socket socketserver spwd sqlite3 ssl
    stat statistics string stringprep struct subprocess sunau symtable sys
    sysconfig syslog tabnanny tarfile telnetlib tempfile termios textwrap threading
    time timeit tkinter token tokenize trace traceback tracemalloc tty turtle
    turtledemo types typing unicodedata unittest urllib uu uuid venv warnings wave
    weakref webbrowser winreg winsound wsgiref xdrlib xml xmlrpc zipapp zipfile
    zipimport zlib zoneinfo""".split()  # noqa: SIM905 - compact explicit compatibility table
)


class UnsupportedEnvironment(ValueError):
    """A precise static-admission rejection, not a failed reproduction."""

    def __init__(self, reason, path=None):
        self.reason = reason
        self.path = path
        super().__init__(f"{path}: {reason}" if path else reason)


class SourceEvidenceRequired(ValueError):
    """Missing/ambiguous implementation evidence, not an environment failure."""


def _repo(value):
    scout.public_repo(value)
    if any(part in {".", ".."} for part in value.split("/")):
        raise ValueError("invalid repository path")
    return value


def normalize_excluded_repos(values):
    """Explicit owner scope only; GitHub repository identities ignore case."""
    return tuple(sorted({_repo(value).casefold() for value in values}))


def _raw_sources(packet, repo):
    """Yield only exact immutable packet URLs; never turn model prose into URLs."""
    for source in packet.get("sources", []):
        if not isinstance(source, dict) or not isinstance(source.get("url"), str):
            continue
        url = source["url"]
        try:
            parsed = urlsplit(url)
        except ValueError:
            continue
        if (
            parsed.scheme != "https"
            or parsed.netloc != "raw.githubusercontent.com"
            or parsed.query
            or parsed.fragment
            or url != "https://raw.githubusercontent.com" + parsed.path
        ):
            continue
        match = re.fullmatch(
            "/" + re.escape(repo) + r"/([0-9a-f]{40})/([A-Za-z0-9_./-]+)",
            parsed.path,
        )
        if not match:
            continue
        commit, path = match.groups()
        if any(part in {"", ".", ".."} for part in path.split("/")):
            continue
        yield {"url": url, "commit": commit, "path": path}


def _first_code_source(packet, repo):
    return next(
        (s for s in _raw_sources(packet, repo) if s["path"].endswith(CODE_SUFFIXES)),
        None,
    )


def candidate_code_source(packet, repo, analysis):
    """Resolve supplied code citations, not an arbitrary companion module.

    A unique cited module establishes provenance, not truth or reachability.
    Multi-module claims require owner selection. Legacy records without evidence
    retain first-code-source routing. Never synthesize URLs from model prose.
    """
    if analysis is None or (isinstance(analysis, dict) and "evidence" not in analysis):
        return _first_code_source(packet, repo)
    if not isinstance(analysis, dict) or not isinstance(analysis.get("evidence"), list):
        raise SourceEvidenceRequired("source evidence is malformed; obtain owning implementation")
    supplied = {
        s["url"] for s in packet.get("sources", [])
        if isinstance(s, dict) and isinstance(s.get("url"), str)
    }
    supplied.update(
        s["url"] for s in packet.get("related_open_items_sample", [])
        if isinstance(s, dict) and isinstance(s.get("url"), str)
    )
    cited = set()
    for ref in analysis["evidence"]:
        if not isinstance(ref, dict) or not isinstance(ref.get("url"), str):
            raise SourceEvidenceRequired("source citation is malformed")
        if ref["url"] not in supplied:
            raise SourceEvidenceRequired("source citation was not supplied in the packet")
        cited.add(ref["url"])
    candidates = {
        s["url"]: s for s in _raw_sources(packet, repo)
        if s["url"] in cited and s["path"].endswith(CODE_SUFFIXES)
    }
    if not candidates:
        raise SourceEvidenceRequired(
            "no cited immutable same-repository implementation; obtain owning source "
            "before choosing a test environment (issue evidence alone is not source selection)"
        )
    if len(candidates) != 1:
        raise SourceEvidenceRequired(
            "multiple cited implementation modules; owner must select the target "
            "and retain caller/consumer context before single-module testing"
        )
    return next(iter(candidates.values()))


def _selection_code_source(packet, repo, analysis):
    # An unresolved lead stays visible; this fallback classifies its language
    # only. load_source resolves evidence again and never fetches this fallback.
    try:
        return candidate_code_source(packet, repo, analysis)
    except SourceEvidenceRequired:
        return _first_code_source(packet, repo)


def _primary_packet_suffix(raw_packet, suffixes, raw_result):
    """Validate immutable source identity and language before SQLite LIMIT."""
    try:
        packet = json.loads(raw_packet)
        analysis = json.loads(raw_result)["analysis"]
        if not isinstance(analysis, dict):
            return 0
        item = _selection_code_source(packet, _repo(packet["repo"]), analysis)
        return int(item is not None and item["path"].endswith(suffixes))
    except (ValueError, TypeError, KeyError, AttributeError):
        return 0


def select_leads(
    root, limit=20, *, exclude_source_ids=(), exclude_keys=(), scan_limit=None,
    source_ids=None, owner_review=False, native_cpu=False, owner_language=None,
    exclude_repos=(), include_needs_context=False, repositories=None,
):
    """Return source-pinned REVIEW leads fairly; no DB/cache writes.

    Reproduction plans come first within each repository. canonical_key is exact
    normalized text/path deduplication, not semantic hypothesis uniqueness.
    Unique supplied code citations select the target; unresolved claims stay
    visible but cannot enter automatic source testing. Legacy records use the
    first immutable code source, never a Python companion of a native target.
    owner_review admits all code languages. native_cpu selects Go/Rust;
    owner_language selects one supported language (not CUDA/HIP). These mutually
    exclusive modes mark ALL selected leads owner-only so stage() cannot
    accidentally schedule them in the automatic model queue.
    This broadens source inspection, not execution or qualification support.
    source_ids optionally restricts selection to known job IDs before decoding
    packets or applying LIMIT. It does not bypass any admission/exclusion rule.
    include_needs_context permits one explicitly named unresolved source for
    owner_review only. The original state/analysis are preserved, not upgraded
    to REVIEW or automatic reproduction. No bulk or implicit context intake.
    Owner selections carry bounded same-file deferral advice when available;
    advice never filters candidates or changes their source analysis.
    repositories optionally limits selection to explicit GitHub repositories,
    before scan_limit/fair ordering. None retains all historical repositories;
    an empty collection selects none. It grants no execution or policy approval.
    A FAILED follow-up does not retire its REVIEW parent from owner-only
    inspection. Active or accepted follow-ups still supersede that parent;
    automatic model intake retains the original leaf-only rule.
    """
    if type(owner_review) is not bool:
        raise ValueError("owner_review must be a boolean")
    if type(include_needs_context) is not bool:
        raise ValueError("include_needs_context must be a boolean")
    if type(native_cpu) is not bool:
        raise ValueError("native_cpu must be a boolean")
    if owner_language is not None and (
        not isinstance(owner_language, str) or owner_language not in OWNER_LANGUAGE_SUFFIXES
    ):
        raise ValueError("owner_language must name a supported language")
    if sum((owner_review, native_cpu, owner_language is not None)) > 1:
        raise ValueError("owner_review, native_cpu and owner_language are mutually exclusive")
    owner_only = owner_review or native_cpu or owner_language is not None
    suffixes = (
        CODE_SUFFIXES if owner_review else
        OWNER_LANGUAGE_SUFFIXES[owner_language] if owner_language is not None else
        (".go", ".rs") if native_cpu else (".py",)
    )
    excluded_repos = normalize_excluded_repos(exclude_repos)
    if repositories is not None:
        if (
            not isinstance(repositories, (tuple, list, set, frozenset))
            or len(repositories) > 64
            or any(not isinstance(value, str) or not 1 <= len(value) <= 256
                   for value in repositories)
        ):
            raise ValueError("repositories must be a collection of at most 64 repository names")
        repositories = normalize_excluded_repos(repositories)
    if type(limit) is not int or not 0 <= limit <= 10_000:
        raise ValueError("limit must be an integer between 0 and 10000")
    if source_ids is not None:
        if not isinstance(source_ids, (tuple, list, set, frozenset)) or len(source_ids) > 100:
            raise ValueError("source_ids must be a collection of at most 100 job IDs")
        if any(not isinstance(value, str) or not value or len(value) > 128 for value in source_ids):
            raise ValueError("source_ids must contain nonempty job IDs of at most 128 characters")
        source_ids = tuple(sorted(set(source_ids)))
    if include_needs_context and not (
        owner_review and source_ids is not None and len(source_ids) == 1
    ):
        raise ValueError("context intake requires owner_review=True and one explicit source ID")
    if scan_limit is not None and (
        type(scan_limit) is not int or not 1 <= scan_limit <= 10_000
    ):
        raise ValueError("scan_limit must be an integer between 1 and 10000")
    if not limit or source_ids == () or repositories == ():
        return []
    db_path = (Path(root) / "scout.sqlite").resolve()
    connection = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=15)
    connection.row_factory = sqlite3.Row
    buckets = {}
    seen = set(exclude_keys)
    excluded_ids = set(exclude_source_ids)
    failed_followups = {}
    try:
        connection.execute("PRAGMA query_only=ON")
        connection.create_function(
            "scout_selected_primary", 3,
            lambda job_id, packet, result: (
                0 if job_id in excluded_ids else _primary_packet_suffix(packet, suffixes, result)
            ),
            deterministic=True,
        )
        delivery_db = Path(root) / "delivery" / "delivery.sqlite"
        if delivery_db.is_file():
            connection.execute(
                "ATTACH DATABASE ? AS delivery_queue",
                (delivery_db.resolve().as_uri() + "?mode=ro",),
            )
            unstaged = (
                "AND NOT EXISTS (SELECT 1 FROM delivery_queue.delivery AS d "
                "WHERE d.source_job_id=jobs.id)"
            )
        else:
            unstaged = ""
        # NOT IN materializes the parent set once, avoiding a correlated scan
        # over the entire job history for every REVIEW row.
        source_filter = (
            "id IN (" + ",".join("?" for _ in source_ids) + ") AND "
            if source_ids is not None else ""
        )
        repo_filter = (
            "AND lower(json_extract(packet,'$.repo')) NOT IN ("
            + ",".join("?" for _ in excluded_repos) + ")"
            if excluded_repos else ""
        )
        if repositories is not None:
            repo_filter += (
                " AND lower(json_extract(packet,'$.repo')) IN ("
                + ",".join("?" for _ in repositories) + ")"
            )
        child_filter = " AND state!='FAILED'" if owner_only else ""
        if owner_only:
            for child, parent in connection.execute(
                "SELECT id,json_extract(packet,'$.research.parent_job_id') FROM jobs "
                "WHERE state='FAILED' AND "
                "json_type(packet,'$.research.parent_job_id')='text' "
                "ORDER BY finished DESC,id"
            ):
                context = failed_followups.setdefault(parent, {"count": 0, "job_ids": []})
                context["count"] += 1
                if len(context["job_ids"]) < 4:
                    context["job_ids"].append(child)
        source_state_filter = (
            "state IN ('REVIEW','NEEDS_CONTEXT')" if include_needs_context else "state='REVIEW'"
        )
        query = f"""SELECT id,state,packet,result FROM jobs
            WHERE {source_filter}{source_state_filter} AND id NOT IN (
              SELECT json_extract(packet,'$.research.parent_job_id') FROM jobs
              WHERE json_extract(packet,'$.research.parent_job_id') IS NOT NULL
              {child_filter}
            )
            {repo_filter}
            AND scout_selected_primary(id,packet,result)=1
            {unstaged}
            ORDER BY CASE json_extract(packet,'$.research.stage')
              WHEN 'reproduction_plan' THEN 0 ELSE 1 END, finished DESC, id"""
        if scan_limit is not None:
            query += " LIMIT ?"
        params = (*(source_ids or ()), *excluded_repos, *(repositories or ()),
                  *((scan_limit,) if scan_limit else ()))
        rows = connection.execute(query, params)
        for row in rows:
            try:
                packet = json.loads(row["packet"])
                analysis = json.loads(row["result"])["analysis"]
                repo = _repo(packet["repo"])
                if not isinstance(analysis, dict):
                    continue
                primary = _selection_code_source(packet, repo, analysis)
                if primary is None or not primary["path"].endswith(suffixes):
                    continue
                text = analysis.get("hypothesis") or analysis.get("title") or row["id"]
                if not isinstance(text, str):
                    continue
            except (ValueError, TypeError, KeyError):
                continue
            key = hashlib.sha256(
                scout.dumps(
                    [
                        repo,
                        primary["path"] if primary else None,
                        " ".join(text.casefold().split()),
                    ]
                ).encode("utf-8")
            ).hexdigest()
            if key in seen:
                continue
            seen.add(key)
            buckets.setdefault(repo, deque()).append(
                {
                    "id": row["id"],
                    "repo": repo,
                    "commit": primary["commit"],
                    "packet": packet,
                    "analysis": analysis,
                    "canonical_key": key,
                    **({"owner_source_state": row["state"]} if include_needs_context else {}),
                    **({"verification_route": "OWNER_REVIEW_ONLY"} if owner_only else {}),
                    **({"owner_failed_followups": failed_followups[row["id"]]}
                       if row["id"] in failed_followups else {}),
                }
            )
    finally:
        connection.close()
    selected = []
    active = deque(buckets.values())
    while active and len(selected) < limit:
        bucket = active.popleft()
        selected.append(bucket.popleft())
        if bucket:
            active.append(bucket)
    if owner_only:
        for lead in selected:
            try:
                candidate_code_source(lead["packet"], lead["repo"], lead["analysis"])
                lead["source_selection"] = {
                    "status": "LEGACY_FIRST_SOURCE" if "evidence" not in lead["analysis"] else "RESOLVED_CITATION"
                }
            except SourceEvidenceRequired as error:
                lead["source_selection"] = {
                    "status": "UNRESOLVED", "reason": str(error),
                    "boundary": "commit is a visibility fallback, not an owner-selected test target",
                }
            context = owner_deferral_context(
                root, lead["repo"], lead["packet"].get("sources", []),
                prior_analysis=scout.dumps({"title": lead["analysis"].get("title")}),
            )
            if context:
                lead["owner_deferrals"] = context
    return selected


def _import_notes(tree, path, allow_dependencies=False, package_root=None):
    """Conservative dependency hints for the Python 3.12 native profiles.

    Non-future annotations use pre-3.14 eager evaluation here, regardless of
    the controller's interpreter. These notes are not a Python 3.14 import
    trace; introspection can still evaluate otherwise deferred annotations.
    """
    notes = []
    dependencies = set()
    required = set()
    postponed_annotations = any(
        isinstance(node, ast.ImportFrom)
        and node.module == "__future__"
        and any(alias.name == "annotations" for alias in node.names)
        for node in tree.body
    )

    def check(name, node, deferred):
        root = name.split(".", 1)[0]
        if root in STDLIB_310:
            return
        if name.startswith("."):
            if package_root is None:
                raise UnsupportedEnvironment(
                    f"relative import requires package context (line {node.lineno})",
                    path,
                )
            dependencies.add(package_root)
            if not deferred:
                required.add(package_root)
            notes.append(
                f"relative import requires matched {package_root} package context (line {node.lineno})"
            )
            return
        dependencies.add(root)
        if not deferred:
            required.add(root)
        reason = f"non-Python-3.10-stdlib import: {name}"
        reason += f" (line {node.lineno})"
        if deferred or allow_dependencies:
            notes.append(
                reason
                + (
                    "; optional/lazy, runtime compatibility unknown"
                    if deferred
                    else "; dependency runtime required, compatibility unknown"
                )
            )
        else:
            raise UnsupportedEnvironment(reason, path)

    def optional_handler(handler):
        return handler.type is not None and any(
            isinstance(node, ast.Name)
            and node.id in {"ImportError", "ModuleNotFoundError"}
            for node in ast.walk(handler.type)
        )

    def visit(node, deferred=False):
        if isinstance(node, ast.Import):
            for alias in node.names:
                check(alias.name, node, deferred)
            return
        if isinstance(node, ast.ImportFrom):
            check("." * node.level + (node.module or ""), node, deferred)
            return
        if isinstance(node, ast.Call) and node.args:
            dynamic_import = (
                isinstance(node.func, ast.Name) and node.func.id == "__import__"
            ) or (
                isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "importlib"
                and node.func.attr == "import_module"
            )
            if (
                dynamic_import
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                check(node.args[0].value, node, deferred)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            # Defaults/decorators run when the definition is reached, not when
            # its body is called. Keep the surrounding optional/lazy context.
            for expression in [
                *getattr(node, "decorator_list", []),
                *node.args.defaults,
                *node.args.kw_defaults,
            ]:
                if expression is not None:
                    visit(expression, deferred)
            arguments = [
                *node.args.posonlyargs,
                *node.args.args,
                *node.args.kwonlyargs,
                node.args.vararg,
                node.args.kwarg,
            ]
            annotations = [arg.annotation for arg in arguments if arg is not None] + [
                getattr(node, "returns", None)
            ]
            for annotation in annotations:
                if annotation is not None:
                    visit(annotation, deferred or postponed_annotations)
            body = [node.body] if isinstance(node, ast.Lambda) else node.body
            for child in body:
                visit(child, True)
            return
        if isinstance(node, ast.If):
            type_checking = (
                isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING"
            ) or (
                isinstance(node.test, ast.Attribute)
                and node.test.attr == "TYPE_CHECKING"
            )
            for child in node.body:
                visit(child, deferred or type_checking)
            for child in node.orelse:
                visit(child, deferred)
            return
        if isinstance(node, ast.Try):
            optional = any(optional_handler(handler) for handler in node.handlers)
            for child in node.body:
                visit(child, deferred or optional)
            for handler in node.handlers:
                for child in handler.body:
                    visit(child, deferred or optional)
            for child in node.orelse + node.finalbody:
                visit(child, deferred)
            return
        for child in ast.iter_child_nodes(node):
            visit(child, deferred)

    visit(tree)
    return list(dict.fromkeys(notes)), sorted(dependencies), sorted(required)


def _cache_entry_stat(cache, source_path):
    """Reject links/reparse points, including directory ancestors, before opening."""
    for entry in [*reversed(cache.parents), cache]:
        try:
            info = entry.lstat()
        except FileNotFoundError:
            return None
        if stat.S_ISLNK(info.st_mode) or getattr(
            info, "st_file_attributes", 0
        ) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
            raise UnsupportedEnvironment(
                "source cache path contains a symlink/reparse point", source_path
            )
        if entry != cache and not stat.S_ISDIR(info.st_mode):
            raise UnsupportedEnvironment(
                "source cache ancestor is not a directory", source_path
            )
    if not stat.S_ISREG(info.st_mode):
        raise UnsupportedEnvironment(
            "source cache entry is not a regular file", source_path
        )
    return info


def _cached_source(root, repo, item):
    if root is None:
        return None
    key = hashlib.sha256(
        scout.dumps([repo, item["commit"], item["path"]]).encode("utf-8")
    ).hexdigest()
    cache = Path(root).absolute() / "public-cache" / f"raw-{key}.json"
    try:
        info = _cache_entry_stat(cache, item["path"])
        if info is None:
            return None
        if info.st_size > CACHE_LIMIT:
            raise UnsupportedEnvironment(
                "cached source record exceeds read budget", item["path"]
            )
        descriptor = os.open(
            cache,
            os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0),
        )
        with os.fdopen(descriptor, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise UnsupportedEnvironment(
                    "source cache entry is not a regular file", item["path"]
                )
            data = stream.read(CACHE_LIMIT + 1)
        if len(data) > CACHE_LIMIT:
            raise UnsupportedEnvironment(
                "cached source record exceeds read budget", item["path"]
            )
        value = json.loads(data)
        if isinstance(value, dict) and value.get("url") == item["url"]:
            text = value.get("text")
            return text if isinstance(text, str) else None
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        pass
    return None


def load_source(lead, github_auth=False, *, root=None, allow_dependencies=False):
    """Load one complete public Python module, never execute it or write cache.

    Pass the scout root explicitly for cache reuse; local paths never enter the
    returned public context. Optional/lazy dependencies are reported, not proved
    runnable. Transport errors propagate for the controller to classify.
    """
    if type(allow_dependencies) is not bool:
        raise ValueError("allow_dependencies must be boolean")
    repo = _repo(lead["repo"])
    packet = lead["packet"]
    if packet.get("repo") != repo:
        raise UnsupportedEnvironment("lead/packet repository mismatch")
    item = candidate_code_source(packet, repo, lead.get("analysis"))
    if item is None:
        raise UnsupportedEnvironment("no immutable same-repository code source URL in packet")
    if not item["path"].endswith(".py"):
        raise UnsupportedEnvironment(
            "primary immutable source is not a same-repository Python module"
        )
    path = item["path"]
    if lead.get("commit") is not None and lead["commit"] != item["commit"]:
        raise UnsupportedEnvironment("lead/source revision mismatch", path)
    metadata = json.loads(
        scout.fetch(
            f"https://api.github.com/repos/{repo}",
            limit=100_000,
            github_auth=github_auth,
        )
    )
    if (
        not isinstance(metadata, dict)
        or metadata.get("private") is not False
        or metadata.get("visibility") != "public"
        or metadata.get("full_name", "").casefold() != repo.casefold()
    ):
        raise UnsupportedEnvironment("repository is not explicitly public", path)
    source = _cached_source(root, repo, item)
    if source is None:
        try:
            source = scout.fetch(item["url"], limit=SOURCE_LIMIT, github_auth=False)
        except ValueError as exc:
            if str(exc) == "source exceeds read budget":
                raise UnsupportedEnvironment(
                    "full module exceeds 100000 bytes", path
                ) from exc
            raise
    if not isinstance(source, str) or len(source.encode("utf-8")) > SOURCE_LIMIT:
        raise UnsupportedEnvironment("full module exceeds 100000 UTF-8 bytes", path)
    try:
        tree = ast.parse(source, filename=path, feature_version=(3, 10))
    except (SyntaxError, ValueError) as exc:
        raise UnsupportedEnvironment(
            "not parseable as Python 3.10 source", path
        ) from exc
    package_root = (
        "httpx"
        if allow_dependencies and repo == "encode/httpx" and path.startswith("httpx/")
        else None
    )
    notes, dependencies, required = _import_notes(
        tree, path, allow_dependencies, package_root=package_root
    )
    return {
        "repo": repo,
        "commit": item["commit"],
        "source": source,
        "sha256": hashlib.sha256(source.encode("utf-8")).hexdigest(),
        "path": path,
        "url": item["url"],
        "context": copy.deepcopy(packet),
        "compatibility_notes": notes,
        "dependency_modules": dependencies,
        "required_dependency_modules": required,
        "package_context_required": any(
            isinstance(node, ast.ImportFrom) and node.level > 0
            for node in ast.walk(tree)
        ),
    }
