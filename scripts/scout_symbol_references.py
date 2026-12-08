"""Bounded C-family/Python/JS reference hints from a cached pinned source.

Never execute source or fetch a model-provided target. References, declarations
and preprocessor branches are not a call graph or proof of runtime reachability.
"""

import ast
import hashlib
import re
from bisect import bisect_left, bisect_right
from urllib.parse import unquote, urlsplit

from scout_requested_definition import (
    _explicit_definition_targets,
    cached_qualified_definition_path,
    prefer_supplied_snapshot_source,
)

NATIVE_SUFFIXES = (
    ".c",
    ".cc",
    ".cpp",
    ".cxx",
    ".h",
    ".hh",
    ".hpp",
    ".hxx",
    ".cu",
    ".cuh",
)
SUFFIXES = NATIVE_SUFFIXES + (
    ".py",
    ".js",
    ".mjs",
    ".cjs",
    ".ts",
)
REQUEST = re.compile(
    r"(?<![A-Za-z0-9_])references\(([A-Za-z_][A-Za-z0-9_]{0,127}"
    r"(?:\.[A-Za-z_][A-Za-z0-9_]{0,127}){0,4})\)"
)
PYTHON_CACHE_LIMIT = 1_000_000
LEXICAL_CACHE_LIMIT = 131072


def reference_cache_limit(path):
    """Reuse the source-read budget for native/Python; keep JS scans smaller."""
    return (
        PYTHON_CACHE_LIMIT
        if path.endswith(NATIVE_SUFFIXES + (".py",))
        else LEXICAL_CACHE_LIMIT
    )


def cached_assignment_requests(packet, snapshot, analysis, cached_source):
    """Read one explicit uppercase assignment with its enclosing module ifs.

    Only a unique syntactic binding in an observed, Git-verified Python file
    qualifies. Initializers/guards are source text, never evaluated values or
    runtime reachability. Replace the existing reference read, not its budget.
    """
    request = analysis.get("next_check", "")
    if not isinstance(request, str) or not callable(cached_source):
        return []
    request = request[:2000]
    targets = _explicit_definition_targets(request)
    if (targets is None or len(targets) != 1
            or re.search(r"\blines?\s+\d|(?<!\d)\d{1,7}\s*[-–—]\s*\d{1,7}(?:\b|行)", request)):
        return []
    name = next(iter(targets))
    if not re.fullmatch(r"_*[A-Z][A-Z0-9_]{1,127}", name):
        return []
    translated = re.sub(
        r"(?<![A-Za-z0-9_])definition[ \t]*\([ \t]*" + re.escape(name) + r"[ \t]*\)",
        "references(" + name + ")", request,
    )
    try:
        selected = _reference_source(packet, snapshot, {**analysis, "next_check": translated}, cached_source)
    except (OSError, ValueError):
        return []
    if not selected:
        return []
    _, _, sources, url, path, raw = selected
    if not path.endswith(".py") or not isinstance(snapshot.get("blobs"), dict):
        return []
    prefix = f"https://raw.githubusercontent.com/{packet['repo']}/{snapshot['commit']}/"
    hinted = {unquote(s["url"][len(prefix):]) for s in sources[:8]
              if isinstance(s.get("url"), str) and s["url"].startswith(prefix)
              and isinstance(s.get("text"), str)
              and re.search(r"(?<!\w)" + re.escape(name) + r"(?!\w)", s["text"])}
    named = any(re.search(r"(?<![\w./-])" + re.escape(p) + r"(?![\w./-])", request)
                for p in (path, path.rsplit("/", 1)[-1]))
    if not named and hinted != {path}:
        return []
    body = raw.encode("utf-8")
    if (hashlib.sha1(b"blob " + str(len(body)).encode() + b"\0" + body).hexdigest()
            != snapshot.get("blobs", {}).get(path)):
        return []
    try:
        tree = ast.parse(raw)
    except (SyntaxError, ValueError, RecursionError):
        return []
    nodes = list(ast.walk(tree))
    if any(isinstance(n, ast.alias) and n.name == "*" for n in nodes):
        return []
    bindings = sum(
        (isinstance(n, ast.Name) and n.id == name and isinstance(n.ctx, (ast.Store, ast.Del)))
        or (isinstance(n, ast.arg) and n.arg == name)
        or (isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.name == name)
        or (isinstance(n, ast.alias) and (n.asname or n.name.split(".")[0]) == name)
        or (isinstance(n, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and n.name == name)
        or (isinstance(n, ast.MatchMapping) and n.rest == name)
        for n in nodes
    )
    if bindings != 1:
        return []
    candidates = []

    def visit(statements, guards=()):
        for node in statements:
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                target = node.targets[0]
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                target = node.target
            else:
                target = None
            if isinstance(target, ast.Name) and target.id == name:
                candidates.append((node, guards))
            if isinstance(node, ast.If):
                visit(node.body, guards + (node.lineno,))
                visit(node.orelse, guards + (node.lineno,))

    visit(tree.body)
    if len(candidates) != 1:
        return []
    node, guards = candidates[0]
    start, end = guards[0] if guards else node.lineno, node.end_lineno
    lines = raw.splitlines()
    if (end - start + 1 > 80
            or len("\n".join(f"{i}: {lines[i - 1]}" for i in range(start, end + 1)).encode("utf-8")) > 9000):
        return []
    shown = {}
    for source in sources[:8]:
        if source.get("url") != url or not isinstance(source.get("text"), str):
            continue
        for line in source["text"].splitlines():
            match = re.fullmatch(r"([1-9][0-9]*): (.*)", line)
            if match:
                shown.setdefault(int(match[1]), set()).add(match[2])
    if all(shown.get(i) == {lines[i - 1]} for i in range(start, end + 1)):
        return []
    return [{"path": path, "start": start, "max_lines": end - start + 1, "reference_scan": {
        "complete": False, "scanned_from_line": start, "scanned_through_line": end,
        "python_assignment": name, "assignment_line": node.lineno, "guard_lines": list(guards),
        "scope": "Unique syntactic module assignment with enclosing if text; no value evaluation, runtime binding, immutability or branch reachability proof.",
    }}]


LITERALS = re.compile(
    r"//[^\n]*|/\*[\s\S]*?(?:\*/|\Z)|"
    r"'(?:\\[\s\S]|[^'\\])*'|\"(?:\\[\s\S]|[^\"\\])*\""
)
SIMPLE_INTERPOLATION = re.compile(r"\$\{[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*\}")


def _javascript_code(raw, *, prefix_on_unsupported=False):
    """Mask lexical trivia, or abstain on unsupported slash/template syntax.

    This is a non-exhaustive hint, not a JS/TS parser. Template interpolation is
    opaque: only simple name/member interpolations are admitted, with all their
    references omitted. Regex literals/division, complex interpolations, and
    unterminated trivia abstain rather than invent a resolved reference. When
    requested, retain only the masked complete-line prefix before that trivia.
    """
    output = list(raw)
    index = 0

    def unsupported(start):
        if not prefix_on_unsupported:
            return None
        # Never admit a partial line, even if a symbol precedes the unsupported
        # token. All earlier complete lines have already had trivia masked.
        boundary = raw.rfind("\n", 0, start) + 1
        return "".join(output[:boundary])

    while index < len(raw):
        start = index
        if raw.startswith("//", index):
            end = raw.find("\n", index + 2)
            index = len(raw) if end < 0 else end
        elif raw.startswith("/*", index):
            end = raw.find("*/", index + 2)
            if end < 0:
                return unsupported(start)
            index = end + 2
        elif raw[index] in "'\"`":
            quote = raw[index]
            index += 1
            while index < len(raw) and raw[index] != quote:
                if raw[index] == "\\":
                    index += 2
                elif quote == "`" and raw.startswith("${", index):
                    interpolation = SIMPLE_INTERPOLATION.match(raw, index)
                    if interpolation is None:
                        return unsupported(start)
                    index += len(interpolation[0])
                elif quote != "`" and raw[index] in "\r\n":
                    return unsupported(start)
                else:
                    index += 1
            if index >= len(raw):
                return unsupported(start)
            index += 1
        elif raw[index] == "/":
            # Deliberately do not distinguish regex literals from division.
            return unsupported(start)
        else:
            index += 1
            continue
        for offset in range(start, index):
            if raw[offset] not in "\r\n":
                output[offset] = " "
    return "".join(output)


def _literal_initializer(node):
    """Recognize literal/uppercase-name container syntax, without evaluation."""
    if node is None:
        return False
    container = isinstance(node, (ast.Tuple, ast.List, ast.Set, ast.Dict))
    for child in ast.walk(node):
        if (
            container
            and isinstance(child, ast.Name)
            and isinstance(child.ctx, ast.Load)
            and re.fullmatch(r"[A-Z][A-Z0-9_]{1,127}", child.id)
        ):
            continue  # An observed symbolic entry, not its resolved value.
        if not isinstance(
            child, (ast.Constant, ast.Tuple, ast.List, ast.Set, ast.Dict, ast.Load)
        ):
            return False
        if isinstance(child, ast.Dict) and any(key is None for key in child.keys):
            return False  # Even literal-looking **unpacking is outside this hint.
    return True


def _python_literal_assignments(tree, names):
    """Locate unambiguous module-level literal assignments, without evaluation.

    Only an unqualified uppercase request admits this extra syntax hint. Any
    other syntactic binding of the name (even in another scope) abstains.
    Scalar and container initializers (including symbolic uppercase entries)
    are source hints, not resolved runtime constants, immutable values, class
    attributes or reachability assertions.
    """
    lines = set()
    nodes = list(ast.walk(tree))
    if any(isinstance(node, ast.alias) and node.name == "*" for node in nodes):
        return lines
    for name in names:
        if not re.fullmatch(r"[A-Z][A-Z0-9_]{1,127}", name):
            continue
        candidates = []
        for node in tree.body:
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                target = node.targets[0]
            elif isinstance(node, ast.AnnAssign):
                target = node.target
            else:
                continue
            if (
                isinstance(target, ast.Name)
                and target.id == name
                and _literal_initializer(node.value)
            ):
                candidates.append(node)
        if len(candidates) != 1:
            continue
        bindings = sum(
            (
                isinstance(node, ast.Name)
                and node.id == name
                and isinstance(node.ctx, (ast.Store, ast.Del))
            )
            or (isinstance(node, ast.arg) and node.arg == name)
            or (
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                and node.name == name
            )
            or (
                isinstance(node, ast.alias)
                and (node.asname or node.name.split(".")[0]) == name
            )
            or (
                isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar))
                and node.name == name
            )
            or (isinstance(node, ast.MatchMapping) and node.rest == name)
            for node in nodes
        )
        if bindings == 1:
            lines.add(candidates[0].lineno)
    return lines


def _native_code_lines(raw):
    """Reuse the limited native trivia masking; no macro/binding resolution."""
    if re.search(r'\b(?:u8|u|U|L)?R"', raw):
        return None
    if any(
        m[0].startswith("/*") and not m[0].endswith("*/")
        for m in LITERALS.finditer(raw)
    ):
        return None
    masked = LITERALS.sub(lambda m: re.sub(r"[^\n]", " ", m[0]), raw)
    lines = masked.splitlines()
    directive = False
    for index, line in enumerate(lines):
        if directive or line.lstrip().startswith("#"):
            directive = line.rstrip().endswith("\\")
            lines[index] = ""
    return lines


def native_invocation_hint_line(raw, symbol):
    """Prefer an invocation-shaped occurrence over imports in already-read bytes.

    Return a zero-based line hint, not a resolved call. Declarations and inactive
    branches can match. Unsupported syntax or no match keeps literal fallback.
    """
    if (
        not isinstance(raw, str)
        or len(raw.encode("utf-8")) > PYTHON_CACHE_LIMIT
        or not isinstance(symbol, str)
        or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", symbol)
    ):
        return None
    lines = _native_code_lines(raw)
    if lines is None:
        return None
    masked = "\n".join(lines)
    match = re.search(rf"\b{re.escape(symbol)}\s*\(", masked)
    return masked.count("\n", 0, match.start()) if match else None


def python_invocation_hint_line(raw, symbol):
    """First matching Python call target, not an import or resolved binding.

    A syntactic call can be shadowed, conditional or a decorator. Parse existing
    bounded text only; invalid/unsupported source retains the caller's ordinary
    literal fallback rather than proving that no invocation exists.
    """
    if (
        not isinstance(raw, str)
        or not isinstance(symbol, str)
        or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", symbol)
        or len(raw.encode("utf-8")) > PYTHON_CACHE_LIMIT
        or "\x00" in raw
    ):
        return None
    try:
        tree = ast.parse(raw)
    except (SyntaxError, ValueError, RecursionError):
        return None
    lines = [
        node.func.end_lineno - 1
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, (ast.Name, ast.Attribute))
        and (node.func.id if isinstance(node.func, ast.Name) else node.func.attr)
        == symbol
    ]
    return min(lines) if lines else None


def _reference_source(packet, snapshot, analysis, cached_source):
    """Resolve the existing literal source/cache scope, never a new target."""
    request = analysis.get("next_check", "")
    if not isinstance(request, str):
        return []
    names = list(dict.fromkeys(REQUEST.findall(request[:2000])))
    if not 1 <= len(names) <= 2:
        return []
    symbols = list(dict.fromkeys(name.rsplit(".", 1)[-1] for name in names))
    if not 1 <= len(symbols) <= 2:
        return []
    sources = packet.get("sources", [])
    if not sources:
        return []
    repo, commit = packet.get("repo", ""), snapshot.get("commit", "")
    if not repo or not re.fullmatch(r"[a-f0-9]{40}", commit):
        return []
    # The model can choose among observed files, not introduce a fetch target.
    # Follow-ups often ask about a secondary definition/consumer. Looking only
    # in sources[0] then falls back to another search of the wrong file.
    observed = {}
    for source in sources[:8]:
        parsed = urlsplit(source.get("url", ""))
        match = re.fullmatch(rf"/{re.escape(repo)}/[a-f0-9]{{40}}/(.+)", parsed.path)
        if match:
            observed.setdefault(unquote(match[1]), source)

    def mentioned(value):
        return bool(
            re.search(rf"(?<![\w./-]){re.escape(value)}(?![\w./-])", request[:2000])
        )

    named = [
        path
        for path in observed
        if mentioned(path) or mentioned(path.rsplit("/", 1)[-1])
    ]
    if len(named) > 1 and (
        len({path.rsplit("/", 1)[-1] for path in named}) != 1
        or any(mentioned(path) for path in named)
    ):
        return []  # Explicitly different files still need clarification.
    selected = observed[named[0]] if len(named) == 1 else sources[0]
    if not named or len(named) > 1:
        # A reference request can concern an already-supplied secondary file
        # without repeating its filename. Use only literal excerpt hints; do
        # not scan more caches or interpret them as resolved symbol bindings.
        hinted, hint_sources = {}, {}
        prefix = f"/{repo}/{commit}/"
        for source in sources[:8]:
            url = urlsplit(source.get("url", ""))
            text = source.get("text", "")
            if (url.scheme != "https" or url.netloc != "raw.githubusercontent.com"
                    or url.query or url.fragment or not url.path.startswith(prefix)
                    or not isinstance(text, str)):
                continue
            path = unquote(url.path[len(prefix):])
            if path not in snapshot.get("files", []) or not path.endswith(SUFFIXES):
                continue
            if named and path not in named:
                continue  # Disambiguate only the observed same-basename candidates.
            hint_sources.setdefault(path, source)
            hits = hinted.setdefault(path, set())
            hits.update(symbol for symbol in symbols if re.search(
                rf"(?<![\w$]){re.escape(symbol)}(?![\w$])", text[:9000]
            ))
        matching = [path for path, hits in hinted.items() if hits == set(symbols)]
        if len(matching) == 1:
            selected = hint_sources[matching[0]]
        elif named:
            return []
    selected = prefer_supplied_snapshot_source(sources, selected, repo, commit)
    selected_url = selected.get("url", "")
    url = urlsplit(selected_url)
    revision_path = re.fullmatch(rf"/{re.escape(repo)}/([a-f0-9]{{40}})/(.+)", url.path)
    if (
        url.scheme != "https"
        or url.netloc != "raw.githubusercontent.com"
        or url.query
        or url.fragment
        or revision_path is None
    ):
        return []
    path = unquote(revision_path[2])
    if (
        path not in snapshot.get("files", [])
        or not path.endswith(SUFFIXES)
        or any(part in {"", ".", ".."} for part in path.split("/"))
        or any(c in path for c in "\\:")
        or any(ord(c) < 32 or ord(c) == 127 for c in path)
    ):
        return []
    historical = revision_path[1] != commit
    blobs = snapshot.get("blobs")
    if historical and (
        not isinstance(blobs, dict)
        or not isinstance(blobs.get(path), str)
        or re.fullmatch(r"[a-f0-9]{40}", blobs[path]) is None
    ):
        return []
    raw = cached_source(repo, commit, path)
    if not isinstance(raw, str) or "\x00" in raw:
        return []
    try:
        body = raw.encode("utf-8")
    except UnicodeEncodeError:
        return []
    if len(body) > reference_cache_limit(path):
        return []
    if isinstance(blobs, dict) and path in blobs:
        blob = hashlib.sha1(b"blob " + str(len(body)).encode() + b"\0" + body).hexdigest()
        if blob != blobs[path]:
            return []
    if historical:
        # An observed historical path may route a current cached read only
        # after checking the current tree's blob. Neither its old text nor
        # line ranges count as supplied current evidence below.
        selected_url = url._replace(path=f"/{repo}/{commit}/{revision_path[2]}").geturl()
    return names, symbols, sources, selected_url, path, raw


def _python_owned_local_nodes(tree, raw, sources, selected_url, blob, names):
    """Route local-variable reads from verified visible uses, not a call graph.

    One lexical owner with simple local bindings may replace a module-wide
    first/last search. Nested scopes, globals, conflicting visible owners and
    unverified bytes retain that search. Neither route establishes runtime use.
    """
    if any("." in name for name in names):
        return None
    body = raw.encode("utf-8")
    if hashlib.sha1(b"blob " + str(len(body)).encode() + b"\0" + body).hexdigest() != blob:
        return None
    lines = raw.splitlines()
    visible = set()
    for source in sources[:8]:
        if source.get("url") != selected_url or not isinstance(source.get("text"), str):
            continue
        first, last = source.get("start_line"), source.get("end_line")
        if type(first) is not int or type(last) is not int or not 1 <= first <= last <= len(lines):
            continue
        for number, text in zip(range(first, last + 1), source["text"].splitlines()):
            if text == f"{number}: {lines[number - 1]}":
                visible.add(number)
    functions = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    uses = [n for n in ast.walk(tree) if isinstance(n, ast.Name) and n.id in names and n.lineno in visible]
    if {n.id for n in uses} != set(names):
        return None
    owners = set()
    for use in uses:
        enclosing = [n for n in functions if n.lineno <= use.lineno <= n.end_lineno]
        if not enclosing:
            return None
        owners.add(min(enclosing, key=lambda n: n.end_lineno - n.lineno))
    if len(owners) != 1:
        return None
    owner = owners.pop()
    body_nodes = {n for statement in owner.body for n in ast.walk(statement)}
    if any(use not in body_nodes for use in uses):
        return None  # Defaults and annotations are not that function's body locals.
    nodes = tuple(ast.walk(owner))
    nested_scopes = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda,
                     ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
    if any(n is not owner and isinstance(n, nested_scopes) for n in nodes):
        return None
    if any(isinstance(n, (ast.Global, ast.Nonlocal)) and set(n.names) & set(names) for n in nodes):
        return None
    bindings = {n.id for n in nodes if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
    bindings.update(n.arg for n in nodes if isinstance(n, ast.arg))
    if not set(names) <= bindings:
        return None
    return owner, nodes


def definition_only_reference_path(packet, snapshot, analysis, cached_source):
    """Hint that a named Python class's consumers may be in another file.

    Require one explicit unqualified class reference, one cached module-level
    declaration and no direct syntactic loads or obvious competing bindings.
    Not a resolved binding, exhaustive use inventory or runtime-absence proof;
    callers may reuse their existing bounded repository-search route only.
    """
    request = analysis.get("next_check", "")
    if (not callable(cached_source) or not isinstance(request, str)
            or len(re.findall(r"(?<![A-Za-z0-9_])(?:definition|references)[ \t]*\(", request[:2000])) != 1):
        return None
    selected = _reference_source(packet, snapshot, analysis, cached_source)
    if not selected:
        return None
    names, _, _, _, path, raw = selected
    if (len(names) != 1 or not path.endswith(".py")
            or not re.fullmatch(r"[A-Z][A-Za-z0-9_]{3,127}", names[0])):
        return None
    name = names[0]
    try:
        tree = ast.parse(raw)
    except (SyntaxError, ValueError, RecursionError):
        return None
    declarations = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == name]
    if len(declarations) != 1 or declarations[0].decorator_list:
        return None
    for node in ast.walk(tree):
        if node is declarations[0]:
            continue
        if ((isinstance(node, ast.Name) and node.id == name)
                or (isinstance(node, ast.Attribute) and node.attr == name)
                or (isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef, ast.arg))
                    and getattr(node, "name", getattr(node, "arg", None)) == name)
                or (isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name == name)
                or (isinstance(node, ast.MatchMapping) and node.rest == name)
                or (isinstance(node, ast.alias) and (node.asname or node.name.split('.')[0]) in {name, '*'})
                or (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id in {"getattr", "hasattr"} and len(node.args) >= 2
                    and isinstance(node.args[1], ast.Constant) and node.args[1].value == name)):
            return None
    return path


def cached_reference_import_module(packet, snapshot, analysis, cached_source):
    """A verified plain Python re-export supplies one query literal, not binding.

    Only one explicit references(function) request, an observed same-pin plain
    top-level definition, and its cached parent package's unique direct export
    qualify. No fetch, execution, namespace/sys.path inference or call graph.
    Missing/drifted caches, decorators, shadows and ambiguous targets abstain.
    Narrowing can miss relative imports; it does not prove absence of callers.
    """
    request = analysis.get("next_check", "")
    if (not callable(cached_source) or not isinstance(request, str)
            or len(re.findall(r"(?<![A-Za-z0-9_])(?:definition|references)[ \t]*\(", request[:2000])) != 1):
        return None
    try:
        selected = _reference_source(packet, snapshot, analysis, cached_source)
    except (OSError, UnicodeError, ValueError):
        return None
    if not selected:
        return None
    names, _, _, _, path, raw = selected
    if (len(names) != 1 or "." in names[0] or not path.endswith(".py")
            or path.endswith("/__init__.py")):
        return None
    symbol = names[0]

    def verified(source_path, text, limit):
        if not isinstance(text, str) or "\x00" in text:
            return False
        body = text.encode("utf8")
        return len(body) <= limit and hashlib.sha1(
            b"blob " + str(len(body)).encode() + b"\0" + body
        ).hexdigest() == snapshot.get("blobs", {}).get(source_path)

    if not verified(path, raw, PYTHON_CACHE_LIMIT):
        return None
    try:
        tree = ast.parse(raw)
    except (SyntaxError, ValueError, RecursionError):
        return None
    definitions = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                   and n.name == symbol]
    if len(definitions) != 1 or definitions[0].decorator_list:
        return None

    def competing(tree, allowed):
        for node in ast.walk(tree):
            if node is allowed:
                continue
            if ((isinstance(node, ast.Name) and node.id == symbol
                 and isinstance(node.ctx, (ast.Store, ast.Del)))
                    or (isinstance(node, ast.arg) and node.arg == symbol)
                    or (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                        and node.name == symbol)
                    or (isinstance(node, ast.alias)
                        and (node.name == "*" or (node.asname or node.name.split('.')[0]) == symbol))
                    or (isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name == symbol)
                    or (isinstance(node, ast.MatchMapping) and node.rest == symbol)):
                return True
        return False

    if competing(tree, definitions[0]):
        return None
    files = set(snapshot.get("files", []))
    parts = path[:-3].split("/")
    roots = {node.module.split('.')[0] for node in ast.walk(tree)
             if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module}
    roots.update(alias.name.split('.')[0] for node in ast.walk(tree)
                 if isinstance(node, ast.Import) for alias in node.names)
    anchors = [i for i in range(len(parts) - 1) if parts[i] in roots
               and "/".join(parts[:i + 1]) + "/__init__.py" in files]
    if len(anchors) != 1:
        return None
    anchor = anchors[0]
    if not all(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", p) for p in parts[anchor:]):
        return None
    # Require a regular observed package chain, never guess namespace roots.
    if any("/".join(parts[:i + 1]) + "/__init__.py" not in files
           or "/".join(parts[:i + 1]) + ".py" in files
           for i in range(anchor, len(parts) - 1)):
        return None
    if path[:-3] + "/__init__.py" in files:
        return None
    parent = path.rsplit("/", 1)[0] + "/__init__.py"
    try:
        exported = cached_source(packet["repo"], snapshot["commit"], parent)
        if not verified(parent, exported, LEXICAL_CACHE_LIMIT):
            return None
        package = ast.parse(exported)
    except (OSError, UnicodeError, ValueError, SyntaxError, RecursionError):
        return None
    imports = [(node, alias) for node in package.body if isinstance(node, ast.ImportFrom)
               and node.level == 1 and node.module == parts[-1]
               for alias in node.names if alias.name == symbol and alias.asname in (None, symbol)]
    if len(imports) != 1 or competing(package, imports[0][1]):
        return None
    module = ".".join(parts[anchor:-1])
    return module if len(module) <= 96 and "." in module else None


def cached_definition_reference_requests(packet, snapshot, analysis, cached_source):
    """One explicit Class.method body and one reference replace two reads.

    Both targets must resolve through existing selectors in observed, raw-blob
    verified cache entries. Do not drop the requested body merely because the
    reference selector can fill both slots. No fetch, extra model stage, call
    graph or runtime-identity claim; unsupported/ambiguous pairs keep fallback.
    """
    request = analysis.get("next_check", "")
    if not isinstance(request, str) or not callable(cached_source):
        return []
    request = request[:2000]
    markers = list(re.finditer(
        r"(?<![A-Za-z0-9_])(definition|references)[ \t]*\(", request
    ))
    if len(markers) != 2 or {m[1] for m in markers} != {"definition", "references"}:
        return []
    targets = {}
    for marker in markers:
        closing = request.find(")", marker.end())
        if closing < 0:
            return []
        literal = request[marker.start():closing + 1]
        if marker[1] == "definition":
            if not re.fullmatch(
                r"definition[ \t]*\([ \t]*[A-Z][A-Za-z0-9_]{3,127}"
                r"\.[A-Za-z_][A-Za-z0-9_]{0,127}[ \t]*\)", literal
            ):
                return []
        elif REQUEST.fullmatch(literal) is None:
            return []
        targets[marker[1]] = (literal, marker.start(), closing + 1)
    cache = {}

    def verified(repo, commit, path):
        key = repo, commit, path
        if key not in cache:
            cache[key] = None
            raw = cached_source(repo, commit, path)
            if not isinstance(raw, str) or "\x00" in raw:
                return None
            body = raw.encode("utf-8")
            if len(body) > PYTHON_CACHE_LIMIT:
                return None
            blob = hashlib.sha1(b"blob " + str(len(body)).encode() + b"\0" + body).hexdigest()
            if blob == snapshot.get("blobs", {}).get(path):
                cache[key] = raw
        return cache[key]

    def without(kind):
        _, first, last = targets[kind]
        return {"next_check": request[:first] + request[last:]}

    path = cached_qualified_definition_path(packet, snapshot, without("references"), verified)
    if path is None:
        return []
    references = reference_requests(packet, snapshot, without("definition"), verified, limit=1)
    if not references:
        return []
    definition = {"path": path, "max_lines": 80, "request_hints": targets["definition"][0]}
    reference = {**references[0], "request_hints": targets["references"][0]}
    selected = {"definition": definition, "references": reference}
    return [selected[marker[1]] for marker in markers]


def reference_requests(packet, snapshot, analysis, cached_source, *, limit=2):
    """Honor references(NAME), with <=2 cached same-pin source windows.

    Select an explicitly named supplied file, or a unique supplied excerpt's
    all-symbol hint when no filename is given or a basename is shared.
    An older excerpt can route a current cache entry only with a current-tree
    blob match; its text/ranges never count as already supplied current evidence.
    Excerpt hints only route the read, not establish a binding or reachability.
    Qualified names are terminal-identifier hints, not resolved receivers.
    Python AST loads, attribute targets and literal getattr/hasattr exclude
    comments and local-name declarations. Attribute targets include annotations;
    neither their receiver nor a resulting runtime value is resolved.
    verified visible uses of simple function-local names also include their
    assignments in that one lexical scope, not same-spelled sibling locals.
    unqualified uppercase names also admit unambiguous literal assignments.
    Otherwise a unique import can supply its observed guard, not a resolved value.
    C-family directives/literals are masked; declarations can still match.
    JS/TS scans stop at unsupported syntax with a disclosed complete-line prefix.
    Native dual-symbol requests reserve one last unseen hit per symbol, in
    request order, rather than spending both reads on a more frequent name.
    Pure Python attribute writes at both ends reserve the second slot for the
    first unseen attribute read; a read/write endpoint keeps first/last selection.
    Other first/last unseen windows retain their selection. Neither is an
    exhaustive consumer inventory or reachability proof.
    A Python function that fits one existing line/character window keeps its entry context;
    an already-seen use may expose an unseen part of that bounded function.
    Missing, drifted, ambiguous or unsupported cached sources abstain without
    fetching. Fully shown references/caller ranges do not create another read.
    """
    if type(limit) is not int or not 1 <= limit <= 2:
        raise ValueError("reference context limit must be 1..2")
    selected = _reference_source(packet, snapshot, analysis, cached_source)
    if not selected:
        return []
    names, symbols, sources, selected_url, path, raw = selected
    reference_scan = None
    native_occurrences = None
    python_contexts = {}
    attribute_reads, attribute_writes = set(), set()
    if path.endswith(".py"):
        try:
            tree = ast.parse(raw)
        except (SyntaxError, ValueError, RecursionError):
            return []
        owned = _python_owned_local_nodes(
            tree, raw, sources, selected_url, snapshot.get("blobs", {}).get(path), names,
        )
        nodes = owned[1] if owned else tuple(ast.walk(tree))
        for node in nodes:
            if isinstance(node, ast.Attribute) and node.attr in symbols:
                if isinstance(node.ctx, ast.Load):
                    attribute_reads.add(node.lineno)
                elif isinstance(node.ctx, ast.Store):
                    attribute_writes.add(node.lineno)
            elif (isinstance(node, ast.AugAssign)
                  and isinstance(node.target, ast.Attribute)
                  and node.target.attr in symbols):
                # The AST target is Store, but augmented assignment also reads.
                attribute_reads.add(node.target.lineno)
        occurrences = {
            node.lineno
            for node in nodes
            if isinstance(node, (ast.Name, ast.Attribute))
            and (isinstance(node.ctx, ast.Load)
                 or isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store))
            and (node.id if isinstance(node, ast.Name) else node.attr) in symbols
        }
        if owned:
            owner = owned[0]
            occurrences.update(n.lineno for n in nodes
                               if isinstance(n, ast.Name) and n.id in names
                               and isinstance(n.ctx, ast.Store))
            reference_scan = {
                "complete": False,
                "scanned_from_line": owner.lineno,
                "scanned_through_line": owner.end_lineno,
                "python_local_owner": owner.name,
                "scope": "Verified visible uses select one simple lexical local scope; sibling scopes, runtime binding, reachability and full-file absence are not established.",
            }
        else:
            occurrences.update(_python_literal_assignments(tree, names))
        occurrences.update(
            node.lineno
            for node in nodes
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in {"getattr", "hasattr"}
            and len(node.args) >= 2
            and isinstance(node.args[1], ast.Constant)
            and isinstance(node.args[1].value, str)
            and node.args[1].value in symbols
        )
        ordered = sorted(occurrences)
        lines = raw.splitlines()
        for node in nodes:
            if (not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                    or node.end_lineno is None or node.end_lineno - node.lineno >= 80):
                continue
            bounds = node.lineno, node.end_lineno
            # PublicContext.source numbers lines then caps their text at9000
            # characters. Moving to a huge short function's entry could hide
            # the requested use, even though its line count fits.
            if sum(len(f"{line}: {lines[line - 1]}") + 1 for line in range(bounds[0], bounds[1] + 1)) - 1 > 9000:
                continue
            # Keep the innermost fitting function, without resolving receivers
            # or executing the cached module. Bisect avoids a function/use
            # cross-product for large modules with many independent callers.
            for number in ordered[bisect_left(ordered, bounds[0]):bisect_right(ordered, bounds[1])]:
                previous = python_contexts.get(number)
                if previous is None or bounds[1] - bounds[0] < previous[1] - previous[0]:
                    python_contexts[number] = bounds
    elif path.endswith((".js", ".mjs", ".cjs", ".ts")):
        masked = _javascript_code(raw, prefix_on_unsupported=True)
        if masked is None:
            return []
        if len(masked) < len(raw):
            reference_scan = {
                "complete": False,
                "scanned_through_line": len(masked.splitlines()),
                "scope": "Lexical prefix only; unsupported syntax ends the scan; not reachability or full-file absence proof.",
            }
        occurrences = {
            number
            for symbol in symbols
            for number, line in enumerate(masked.splitlines(), 1)
            if re.search(rf"(?<![\w$]){re.escape(symbol)}(?![\w$])", line)
            and not re.match(
                rf"\s*(?:export\s+)?(?:declare\s+)?(?:type|interface)\s+{re.escape(symbol)}(?![\w$])",
                line,
            )
        }
    else:
        lines = _native_code_lines(raw)
        if lines is None:
            return []
        native_occurrences = {
            symbol: {number for number, line in enumerate(lines, 1)
                     if re.search(rf"\b{re.escape(symbol)}\b", line)}
            for symbol in symbols
        }
        occurrences = (next(iter(native_occurrences.values())) if len(symbols) == 1
                       else set().union(*native_occurrences.values()))

    def supplied(number):
        return any(
            source.get("url") == selected_url
            and type(source.get("start_line")) is int
            and type(source.get("end_line")) is int
            and source["start_line"] <= number <= source["end_line"]
            for source in sources
        )

    hits = [number for number in occurrences if not supplied(number) or (
        number in python_contexts
        and any(not supplied(line) for line in range(python_contexts[number][0], python_contexts[number][1] + 1))
    )]
    if not hits:
        if path.endswith(".py") and not owned:
            return _python_import_windows(tree, names, path, supplied, limit)
        return []
    anchors = (min(hits), max(hits))
    if (
        anchors[0] in attribute_writes - attribute_reads
        and anchors[1] in attribute_writes - attribute_reads
    ):
        reads = attribute_reads.intersection(hits)
        if reads:
            # Initialization/cleanup stores can otherwise consume both slots.
            # Expose the first unseen read instead; this is syntax selection,
            # not a resolved receiver, runtime ordering or complete use list.
            anchors = (anchors[0], min(reads))
    if native_occurrences is not None and len(symbols) == 2:
        per_symbol = [{number for number in native_occurrences[symbol]
                       if not supplied(number)} for symbol in symbols]
        if all(per_symbol):
            anchors = tuple(max(numbers) for numbers in per_symbol)
    requests = []
    for number in dict.fromkeys(anchors):
        first, last = python_contexts.get(number, (number, number))
        if any(r["start"] <= first and last < r["start"] + r["max_lines"] for r in requests):
            continue
        start = python_contexts[number][0] if number in python_contexts else max(1, number - 8)
        if path.endswith(".py") and owned:
            start = max(start, owned[0].lineno)
        selected_request = {"path": path, "start": start, "max_lines": 80}
        if reference_scan is not None:
            selected_request["max_lines"] = min(
                80, reference_scan["scanned_through_line"] - start + 1
            )
            selected_request["reference_scan"] = dict(reference_scan)
        requests.append(selected_request)
        if len(requests) == limit:
            break
    return requests


def _python_import_windows(tree, names, path, supplied, limit):
    """Expose syntax only: unique module-level imports, never resolve bindings."""

    def module_imports(body, guards=()):
        for node in body:
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                yield node, guards
            elif isinstance(node, (ast.If, ast.Try)):
                nested = (*guards, node.lineno)
                yield from module_imports(node.body, nested)
                yield from module_imports(node.orelse, nested)
                if isinstance(node, ast.Try):
                    for handler in node.handlers:
                        yield from module_imports(
                            handler.body, (*nested, handler.lineno)
                        )
                    yield from module_imports(node.finalbody, nested)

    imports = list(module_imports(tree.body))
    requests = []
    for name in names:
        if "." in name:
            continue  # A receiver's attribute need not be this module's import.
        matches = []
        for node, guards in imports:
            for alias in node.names:
                local = alias.asname or (
                    alias.name.split(".")[0]
                    if isinstance(node, ast.Import)
                    else alias.name
                )
                if local == name:
                    matches.append((node, guards))
        if len(matches) != 1:
            continue
        node, guards = matches[0]
        first = min([node.lineno, *(g for g in guards if not supplied(g))])
        last = node.end_lineno
        if last - first >= 80 or all(supplied(n) for n in range(node.lineno, last + 1)):
            continue
        if any(r["start"] <= first and last < r["start"] + 80 for r in requests):
            continue
        # Keep the entire import statement within the existing window budget.
        requests.append(
            {"path": path, "start": max(1, first - 8, last - 79), "max_lines": 80}
        )
        if len(requests) == limit:
            break
    return requests
