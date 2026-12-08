"""Bounded hints for missing import definitions, never a resolver proof.

Use only cached, pinned primary source and members of the same observed tree.
No source execution, cache fill, model-created fetch target, or quality verdict.
Unsupported syntax/resolution leaves ordinary context acquisition unchanged.
"""

import ast
import hashlib
import re
from urllib.parse import unquote, urlsplit

from scout_go_context import go_import_requests
from scout_source_window import _physical_lines
from scout_requested_definition import (
    _explicit_definition_targets,
    explicit_class_member_focus,
    prefer_supplied_snapshot_source,
    requested_code_search_symbols,
    requested_function_window,
)
from scout_test_import import imported_test_definition_choice, named_test_definition_query

IDENT = r"[A-Za-z_$][A-Za-z0-9_$]*"
# Bound cached AST inputs independently of the smaller emitted source windows.
MAX_CACHED_IMPORT_BYTES = 256 * 1024
MODULE_MEMBER_QUERY = re.compile(
    r"(?<![A-Za-z0-9_])definition[ \t]*\([ \t]*"
    r"([A-Za-z_]\w*)\.([A-Za-z_]\w*)\.([A-Za-z_]\w*)[ \t]*\)"
)
NAMED_IMPORT = re.compile(
    rf"import\s+(?:type\s+)?(?:{IDENT}\s*,\s*)?"
    r"\{([^{};]{1,4000})\}\s*from\s*(['\"])([^'\"\r\n\\]{1,512})\2\s*;?"
)
OTHER_IMPORT = re.compile(
    rf"import\s+(?:(?:{IDENT}|\*\s+as\s+{IDENT})\s+from\s+)?"
    r"(['\"])[^'\"\r\n\\]{1,512}\1\s*;?"
)
DIRECTIVE = re.compile(r"(['\"])[A-Za-z _-]{1,40}\1\s*;")


def _trivia(raw, pos):
    while pos < len(raw):
        match = re.match(r"\s+|//[^\n]*|/\*[\s\S]*?\*/", raw[pos:])
        if match is None:
            break
        pos += match.end()
    return pos


def _js_bindings(raw):
    """Conservatively scan the import prefix, not strings or later source text."""
    pos = 0
    for _ in range(128):
        pos = _trivia(raw, pos)
        directive = DIRECTIVE.match(raw, pos)
        if directive:
            pos = directive.end()
            continue
        match = NAMED_IMPORT.match(raw, pos)
        if match:
            for entry in match[1].split(","):
                name = re.fullmatch(
                    rf"\s*(?:type\s+)?({IDENT})(?:\s+as\s+({IDENT}))?\s*", entry
                )
                if name:
                    yield name[2] or name[1], name[1], match[3]
            pos = match.end()
            continue
        other = OTHER_IMPORT.match(raw, pos)
        if other:
            pos = other.end()
            continue
        break  # Unsupported/import-later syntax is not guessed.


def _bindings(path, raw):
    if path.endswith(".py"):
        try:
            tree = ast.parse(raw)
        except (SyntaxError, ValueError, RecursionError):
            return
        # Deferred imports occur in free functions and direct class methods.
        # Gather lexical hints from either, without entering nested declarations
        # or treating a conditional import as proof of a runtime binding.
        # Competing observed targets still cause import_requests() to abstain.
        nodes = list(tree.body)
        owners = [node for node in tree.body
                  if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                owners.extend(method for method in node.body
                              if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)))
        for owner in owners:
            pending = list(owner.body)
            while pending:
                node = pending.pop()
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    continue
                nodes.append(node)
                pending.extend(ast.iter_child_nodes(node))
        for node in nodes:
            if not isinstance(node, ast.ImportFrom) or not node.module:
                continue
            module = node.module.replace(".", "/")
            if node.level:
                module = "../" * (node.level - 1) + "./" + module
            for name in node.names:
                if name.name != "*":
                    yield name.asname or name.name, name.name, module
    elif path.endswith((".ts", ".tsx", ".js", ".jsx", ".mts", ".mjs", ".cts", ".cjs")):
        yield from _js_bindings(raw)


def _resolve(path, module, files):
    if not module.startswith(("./", "../")):
        return (
            _absolute_python_target(path, module, files)
            if path.endswith(".py")
            else None
        )
    parts = path.split("/")[:-1]
    for part in module.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if not parts:
                return None
            parts.pop()
        elif any(c in part for c in "\\:?%#") or any(ord(c) < 32 for c in part):
            return None
        else:
            parts.append(part)
    base = "/".join(parts)
    if path.endswith(".py"):
        choices = [base + ".py", base + "/__init__.py"]
    else:
        rewrites = {
            ".js": (".ts", ".tsx", ".js"),
            ".mjs": (".mts", ".mjs"),
            ".cjs": (".cts", ".cjs"),
        }
        suffix = "." + base.rsplit(".", 1)[-1]
        if suffix in rewrites:
            choices = [base[: -len(suffix)] + ext for ext in rewrites[suffix]]
        elif suffix in {".ts", ".tsx", ".mts", ".cts", ".jsx"}:
            choices = [base]
        else:
            choices = [
                base + ext for ext in (".ts", ".tsx", ".js", "/index.ts", "/index.js")
            ]
    observed = [p for p in choices if p in files and p != path]
    return observed[0] if len(observed) == 1 else None


def _absolute_python_target(path, module, files):
    """Same-package tree hints only; not installed/sys.path import resolution.

    Observe the regular package anchor containing the primary source. This
    admits root/src/python layouts without guessing a repository-wide search
    path. Namespace packages, cross-package imports and competing roots or
    module/package targets abstain. Never import or fetch candidate modules.
    """
    parts = module.split("/")
    if not all(re.fullmatch(r"[A-Za-z_]\w*", part) for part in parts):
        return None
    anchor = parts[0] + "/__init__.py"
    roots = []
    for observed in files:
        if observed != anchor and not observed.endswith("/" + anchor):
            continue
        prefix = observed[: -len(anchor)]
        if path.startswith(prefix + parts[0] + "/"):
            roots.append(prefix)
    if len(roots) != 1:
        return None
    base = roots[0] + module
    targets = [
        target
        for target in (base + ".py", base + "/__init__.py")
        if target in files and target != path
    ]
    return targets[0] if len(targets) == 1 else None


def _static_export_target(path, raw, symbol, files, blob):
    """One explicit package re-export hint from verified cached source bytes."""
    if (not path.endswith("/__init__.py") or not isinstance(raw, str)
            or len(raw.encode("utf-8")) > MAX_CACHED_IMPORT_BYTES or "\x00" in raw
            or not isinstance(blob, str) or not re.fullmatch(r"[a-f0-9]{40}", blob)):
        return None
    body = raw.encode("utf-8")
    if hashlib.sha1(b"blob " + str(len(body)).encode() + b"\0" + body).hexdigest() != blob:
        return None
    try:
        tree = ast.parse(raw)
        declarations = [n for n in tree.body if isinstance(n, ast.Assign)
                        and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name)
                        and n.targets[0].id == "__all__"]
        if len(declarations) != 1:
            return None
        exports = ast.literal_eval(declarations[0].value)
    except (SyntaxError, ValueError, TypeError, RecursionError):
        return None
    if (not isinstance(exports, (list, tuple)) or symbol not in exports
            or not all(isinstance(name, str) for name in exports)):
        return None
    for node in tree.body:
        if node is declarations[0] or (
            isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            continue
        if not isinstance(node, ast.ImportFrom) or any(n.name == "*" for n in node.names):
            return None
    matches = [(imported, _resolve(path, module, files))
               for local, imported, module in _bindings(path, raw) if local == symbol]
    if len(matches) != 1 or matches[0][1] is None:
        return None
    imported, target = matches[0]
    return target, imported


def _lazy_export_target(path, raw, symbol, files):
    """Hint for a literal __all__ / simple getattr-module forwarding package.

    Only a previously supplied, cached package can be followed one step. This
    is not Python import resolution: unsupported or competing exports abstain.
    """
    if not path.endswith("/__init__.py") or not isinstance(raw, str):
        return None
    if len(raw.encode("utf-8")) > MAX_CACHED_IMPORT_BYTES or "\x00" in raw:
        return None
    try:
        tree = ast.parse(raw)
    except (SyntaxError, ValueError, RecursionError):
        return None
    declarations = [
        node
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets)
    ]
    hooks = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "__getattr__"
    ]
    if len(declarations) != 1 or len(hooks) != 1:
        return None
    try:
        exports = ast.literal_eval(declarations[0].value)
    except (ValueError, TypeError, SyntaxError, RecursionError):
        return None
    if not isinstance(exports, (list, tuple)) or symbol not in exports:
        return None
    if not all(isinstance(item, str) for item in exports):
        return None
    hook = hooks[0]
    args = hook.args
    if (
        args.posonlyargs
        or len(args.args) != 1
        or args.vararg
        or args.kwarg
        or args.kwonlyargs
        or args.defaults
        or len(hook.body) != 2
        or not isinstance(hook.body[1], ast.Raise)
    ):
        return None
    name = args.args[0].arg
    branch = hook.body[0]
    if (
        not isinstance(branch, ast.If)
        or branch.orelse
        or len(branch.body) != 2
        or ast.dump(branch.test)
        != ast.dump(ast.parse(f"{name} in __all__", mode="eval").body)
    ):
        return None
    imported, returned = branch.body
    if (
        not isinstance(imported, ast.ImportFrom)
        or not imported.level
        or len(imported.names) != 1
        or imported.names[0].name == "*"
        or not isinstance(returned, ast.Return)
        or not isinstance(returned.value, ast.Call)
    ):
        return None
    entry = imported.names[0]
    module_name = entry.asname or entry.name
    if ast.dump(returned.value) != ast.dump(
        ast.parse(f"getattr({module_name}, {name})", mode="eval").body
    ):
        return None
    module = "../" * (imported.level - 1) + "./"
    if imported.module:
        module += imported.module.replace(".", "/") + "/"
    module += entry.name
    return _resolve(path, module, files)


def _fully_supplied(sources, url):
    return any(
        source.get("url") == url
        and source.get("truncated") is False
        and source.get("start_line") == 1
        and type(source.get("total_lines")) is int
        and source["total_lines"] > 0
        and type(source.get("end_line")) is int
        and source["end_line"] >= source["total_lines"]
        for source in sources
    )


def _module_member_request(path, raw, files, sources, repo, commit, blob, hints):
    """One explicit module-alias hint, not runtime name or inheritance proof."""
    markers = re.findall(
        r"(?<![A-Za-z0-9_])(definition|references|repository_references)[ \t]*\(",
        hints[:2000],
    )
    match = MODULE_MEMBER_QUERY.search(hints[:2000])
    if markers != ["definition"] or match is None or re.search(
        r"\blines?\s+\d|(?<!\d)\d{1,7}\s*[-–—]\s*\d{1,7}(?:\b|行)", hints[:2000]
    ):
        return []
    data = raw.encode("utf8")
    if hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest() != blob:
        return []
    alias, owner, member = match.groups()
    try:
        tree = ast.parse(raw)
    except (SyntaxError, ValueError, RecursionError):
        return []
    imports = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for entry in node.names:
                if entry.name == "*":
                    return []
                bound = entry.asname or (entry.name.split(".")[0]
                                         if isinstance(node, ast.Import) else entry.name)
                if bound == alias:
                    imports.append((node, entry))
        if (isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del))
                and node.id == alias
                or isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name == alias
                or isinstance(node, ast.arg) and node.arg == alias
                or isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar))
                and node.name == alias):
            return []
        if isinstance(node, (ast.Attribute, ast.Subscript)) and isinstance(node.ctx, (ast.Store, ast.Del)):
            base = node.value
            while isinstance(base, (ast.Attribute, ast.Subscript)):
                base = base.value
            if isinstance(base, ast.Name) and base.id == alias:
                return []
    if len(imports) != 1 or imports[0][0] not in tree.body or imports[0][1].asname != alias:
        return []
    node, entry = imports[0]
    module = entry.name.replace(".", "/")
    if isinstance(node, ast.ImportFrom):
        parent = node.module.replace(".", "/") if node.module else ""
        if node.level:
            parent = "../" * (node.level - 1) + "./" + parent
        package = _resolve(path, parent, files)
        if package is None or not package.endswith("/__init__.py"):
            return []
        if node.module:
            module = node.module.replace(".", "/") + "/" + module
        if node.level:
            module = "../" * (node.level - 1) + "./" + module
    target = _resolve(path, module, files)
    if target is None or target.endswith("/__init__.py"):
        return []
    url = f"https://raw.githubusercontent.com/{repo}/{commit}/{target}"
    if _fully_supplied(sources, url):
        return []
    return [{"path": target, "hints": owner, "max_lines": 80,
             "request_hints": f"definition({owner}.{member})"}]


def import_requests(packet, snapshot, analysis, cached_source, *, limit=2):
    """Propose <=2 definitions explicitly requested in the prior next_check.

    Same-file free functions, deferred method imports, named aliases and
    .js -> .ts are hints only.
    An explicitly named already-supplied module may replace the primary source;
    ambiguous basenames or unverified revision drift abstain. An older cached
    primary may supply syntax only when its UTF-8 Git blob equals this tree's
    blob. Returned paths are still acquired at the current snapshot; old packet
    text and URLs are never relabeled. Reports are not code modules.
    Local JS function declarations are lexical, not a complete language parser.
    Python named relative and observed same-package absolute imports supply
    module hints, not proof of local-name or installed-package resolution.
    A complete module already supplied is not requested again. One explicit
    definition can follow a cached, blob-bound static package export without
    first spending a source slot on that package. Other package/lazy exports
    retain the supplied-module boundary.
    Ambiguous declarations/tree members,
    absent cache, changed blobs, bare package imports and wildcard imports abstain.
    The callback must be a read-only cache lookup, not another acquisition step.
    """
    if type(limit) is not int or not 1 <= limit <= 2:
        raise ValueError("import context limit must be 1..2")
    hints = analysis.get("next_check", "")
    if not isinstance(hints, str):
        return []
    request_markers = re.findall(
        r"(?<![A-Za-z0-9_])(definition|references)[ \t]*\(", hints[:2000]
    )
    explicit_definition = (
        _explicit_definition_targets(hints[:2000])
        if request_markers == ["definition"] else None
    )
    reference_targets = set(requested_code_search_symbols(hints)) if (
        request_markers and all(kind == "references" for kind in request_markers)
    ) else set()
    requested = list(dict.fromkeys(re.findall(IDENT, hints[:4000])))[:64]
    sources = packet.get("sources", [])
    if not sources or not requested:
        return []
    repo, commit = packet.get("repo", ""), snapshot.get("commit", "")
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        return []
    observed = {}
    for source in sources[:8]:
        parsed = urlsplit(source.get("url", ""))
        match = re.fullmatch(rf"/{re.escape(repo)}/[a-f0-9]{{40}}/(.+)", parsed.path)
        if parsed.scheme == "https" and parsed.netloc == "raw.githubusercontent.com" and match:
            observed.setdefault(unquote(match[1]), source)

    def mentioned(value):
        return bool(re.search(
            rf"(?<![\w./-]){re.escape(value)}(?![\w./-])", hints[:2000]
        ))

    named = [path for path in observed
             if mentioned(path) or mentioned(path.rsplit("/", 1)[-1])]
    if len(named) > 1:
        return []
    selected = observed[named[0]] if named else sources[0]
    selected = prefer_supplied_snapshot_source(sources, selected, repo, commit)
    url = urlsplit(selected.get("url", ""))
    match = re.fullmatch(rf"/{re.escape(repo)}/([a-f0-9]{{40}})/(.+)", url.path)
    if (
        not repo
        or url.scheme != "https"
        or url.netloc != "raw.githubusercontent.com"
        or url.query
        or url.fragment
        or match is None
    ):
        return []
    revision, path = match[1], unquote(match[2])
    files = set(snapshot.get("files", []))
    if path not in files or any(p in {"", ".", ".."} for p in path.split("/")):
        return []
    blob = snapshot.get("blobs", {}).get(path)
    if revision != commit and (
        not isinstance(blob, str) or not re.fullmatch(r"[a-f0-9]{40}", blob)
    ):
        return []
    raw = cached_source(repo, revision, path)
    if not isinstance(raw, str) or len(raw.encode("utf-8")) > MAX_CACHED_IMPORT_BYTES or "\x00" in raw:
        return []
    if revision != commit:
        body = raw.encode("utf-8")
        identity = hashlib.sha1(b"blob " + str(len(body)).encode() + b"\0" + body).hexdigest()
        if identity != blob:
            return []
    # A named test outside the production package still has a literal import.
    # Require its exact cached blob and explicit test/definition pair; do not
    # fall through to module-wide hints when the scoped binding is ambiguous.
    if path.endswith(".py") and path.rsplit("/", 1)[-1].startswith("test_"):
        tests = set(re.findall(r"(?<![\w.])(test_[A-Za-z0-9_]+)(?![\w.])", hints[:2000]))
        definitions = re.findall(r"(?<![\w.])definition\(\s*([A-Za-z_]\w*)\s*\)", hints[:2000])
        if tests and definitions:
            body = raw.encode("utf-8")
            identity = hashlib.sha1(b"blob " + str(len(body)).encode() + b"\0" + body).hexdigest()
            if len(tests) != 1 or len(definitions) != 1 or identity != blob:
                return []
            test, symbol = named_test_definition_query(hints)
            choice = imported_test_definition_choice(
                raw, files, test=test, symbol=symbol)
            if choice["status"] != "SELECTED":
                return []
            target = choice["path"]
            target_url = f"https://raw.githubusercontent.com/{repo}/{commit}/{target}"
            if _fully_supplied(sources, target_url):
                return []
            return [{"path": target, "hints": choice["symbol"], "max_lines": 80,
                     "request_hints": f"definition({choice['symbol']})"}]
    if path.endswith(".go"):
        return go_import_requests(path, raw, files, sources, repo, commit, hints,
                                  cached_source, limit=limit)
    if path.endswith(".py") and MODULE_MEMBER_QUERY.search(hints[:2000]):
        return _module_member_request(path, raw, files, sources, repo, commit, blob, hints)
    bindings = {}
    for local, imported, module in _bindings(path, raw):
        target = _resolve(path, module, files)
        if target:
            bindings.setdefault(local, set()).add((imported, target))
    declarations = _local_functions(path, raw)
    focused = explicit_class_member_focus(hints)
    focus_binding = False
    if focused is not None and path.endswith('.py'):
        try:
            tree = ast.parse(raw)
            imports = [node for node in tree.body if isinstance(node, ast.ImportFrom)
                       and any((a.asname or a.name) == focused['owner'] for a in node.names)]
            shadowed = any(
                isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)) and node.id == focused['owner']
                or isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == focused['owner']
                or isinstance(node, ast.arg) and node.arg == focused['owner']
                for node in ast.walk(tree)
            )
            focus_binding = len(imports) == 1 and not shadowed
        except (SyntaxError, ValueError, RecursionError):
            pass
    if (focused is not None and path.endswith('.py') and limit == 2
            and focus_binding
            and hashlib.sha1(b'blob '+str(len(raw.encode('utf8'))).encode()+b'\0'+raw.encode('utf8')).hexdigest() == blob):
        candidates = bindings.get(focused['owner'], set())
        if len(candidates) == 1 and focused['owner'] not in declarations:
            imported, target = next(iter(candidates))
            literal_paths = re.findall(r'(?<![\w/])(?:[\w.-]+/)*[\w.-]+\.py(?![\w/])', hints[:2000])
            if any(p not in {target, target.rsplit('/', 1)[-1]} for p in literal_paths):
                return []
            focused_requests = [
                {'path': target, 'max_lines': 80,
                 'request_hints': f'definition({imported}.{member})'}
                for member in focused['members']
            ]
            target_raw = cached_source(repo, commit, target)
            if target_raw is None:
                # Literal import/member hints, not declaration-existence proof.
                # The ordinary pinned reader verifies each requested method.
                return focused_requests
            if isinstance(target_raw, str) and '\x00' not in target_raw:
                body = target_raw.encode('utf8')
                if (len(body) <= MAX_CACHED_IMPORT_BYTES
                        and hashlib.sha1(b'blob '+str(len(body)).encode()+b'\0'+body).hexdigest()
                        == snapshot.get('blobs', {}).get(target)):
                    lines = _physical_lines(target_raw)
                    requests = []
                    for member in focused['members']:
                        query = f'definition({imported}.{member})'
                        declaration = requested_function_window(lines, query)
                        if declaration is None or not 1 <= declaration['end_line']-declaration['start_line']+1 <= 80:
                            break
                        start, end = declaration['start_line'], declaration['end_line']
                        if len('\n'.join(f'{n}: {lines[n-1]}' for n in range(start, end+1))) > 9000:
                            break
                        requests.append({'path': target, 'max_lines': 80, 'request_hints': query})
                    if len(requests) == 2:
                        return requests
    qualified = set(re.findall(rf"\.({IDENT})\b", hints[:4000]))
    requests, paths = [], set()
    for symbol in requested:
        candidates = bindings.get(symbol, set())
        local = declarations.get(symbol, [])
        if local:
            # A declaration window does not answer an explicit caller request.
            if symbol in reference_targets:
                continue
            # Do not resolve methods, overloads or competing imported/local names.
            if len(local) != 1 or candidates or symbol in qualified:
                continue
            start = max(1, local[0] - 8)
            end = min(len(raw.splitlines()), start + 79)
            if path in paths or any(
                source.get("url") == selected["url"]
                and type(source.get("start_line")) is int
                and type(source.get("end_line")) is int
                and source["start_line"] <= start
                and source["end_line"] >= end
                for source in sources
            ):
                continue
            paths.add(path)
            requests.append({"path": path, "start": start, "max_lines": 80})
            if len(requests) == limit:
                break
            continue
        if len(candidates) != 1:
            continue
        imported, target = next(iter(candidates))
        if target in paths:
            continue
        target_url = f"https://raw.githubusercontent.com/{repo}/{commit}/{target}"
        target_supplied = _fully_supplied(sources, target_url)
        package_blob = snapshot.get("blobs", {}).get(target)
        cached_static_hint = (
            explicit_definition is not None
            and target.endswith("/__init__.py")
            and isinstance(package_blob, str)
            and re.fullmatch(r"[a-f0-9]{40}", package_blob) is not None
        )
        if target_supplied or cached_static_hint:
            package_source = (
                cached_source(repo, commit, target) if target.endswith("/__init__.py") else None
            )
            static_export = _static_export_target(
                target, package_source, imported, files, package_blob
            )
            forwarded = (
                _lazy_export_target(
                    target, package_source, imported, files
                )
                if target_supplied and target.endswith("/__init__.py") and static_export is None
                else None
            )
            if static_export is not None:
                forwarded, imported = static_export
            if forwarded:
                if forwarded in paths:
                    continue
                target = forwarded
                target_url = f"https://raw.githubusercontent.com/{repo}/{commit}/{target}"
                if _fully_supplied(sources, target_url):
                    continue
            elif target_supplied:
                continue
            # An unverified/missing/non-static cached export does not suppress
            # the ordinary request for a package the model has not seen.
        paths.add(target)
        request = {"path": target, "hints": imported, "max_lines": 80}
        if path.endswith(".py"):
            members = set(re.findall(
                rf"(?<![\w.]){re.escape(symbol)}\.([A-Za-z_]\w*)(?![\w.])",
                hints[:2000],
            ))
            if len(members) == 1:
                # Preserve the requested member across an alias/import hop.
                # Only the pinned target reader can verify its declaration.
                request["request_hints"] = f"definition({imported}.{next(iter(members))})"
            elif not members and imported != symbol and explicit_definition == {symbol}:
                # The local alias may name a different declaration in the target
                # module. Preserve the observed exported name across this hop.
                request["request_hints"] = f"definition({imported})"
        requests.append(request)
        if len(requests) == limit:
            break
    return requests


def _local_functions(path, raw):
    """Locate free-function declarations without executing or resolving source.

    Python uses AST module ownership. JS/TS masks ordinary comments/literals and
    tracks lexical braces; unsupported syntax can miss declarations. These are
    acquisition hints, never proof of binding, reachability or language validity.
    """
    found = {}
    if path.endswith(".py"):
        try:
            tree = ast.parse(raw)
        except (SyntaxError, ValueError, RecursionError):
            return found
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                found.setdefault(node.name, []).append(node.lineno)
        return found
    if not path.endswith(
        (".ts", ".tsx", ".js", ".jsx", ".mts", ".mjs", ".cts", ".cjs")
    ):
        return found
    literals = re.compile(
        r"//[^\n]*|/\*[\s\S]*?\*/|"
        r"'(?:\\[\s\S]|[^'\\])*'|\"(?:\\[\s\S]|[^\"\\])*\"|"
        r"`(?:\\[\s\S]|[^`\\])*`"
    )
    masked = literals.sub(lambda match: re.sub(r"[^\n]", " ", match[0]), raw)
    declaration = re.compile(
        rf"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+({IDENT})\s*\("
    )
    depth = 0
    for number, line in enumerate(masked.splitlines(), 1):
        match = declaration.match(line) if depth == 0 else None
        if match:
            found.setdefault(match[1], []).append(number)
        depth += line.count("{") - line.count("}")
        if depth < 0:
            return {}
    return found if depth == 0 else {}
