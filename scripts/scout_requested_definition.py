"""Python declarations and explicitly requested C++/Rust literal locations.

Syntax-only, never imported/executed code or production-reachability proof.
Ambiguous/missing declarations fall back to existing context selection. C++/Rust
locations are explicitly lexical, not parsed definitions or complete bodies.
Request marker names are ASCII DSL tokens: adjacent Unicode prose is allowed,
but an ASCII identifier prefix must not turn xdefinition(...) into a request.
"""
import ast
import hashlib
import io
import json
import re
import symtable
import tokenize
from urllib.parse import unquote, urlsplit

if __package__:
    from .scout_source_window import _physical_lines
else:
    from scout_source_window import _physical_lines


def _declaration_start_line(node, text):
    start = node.lineno
    if node.decorator_list:
        first_expression = min(decorator.lineno for decorator in node.decorator_list)
        for token in tokenize.generate_tokens(io.StringIO(text).readline):
            if token.start[0] > first_expression:
                break
            if (token.type == tokenize.OP and token.string == '@'
                    and token.start[1] == node.col_offset):
                start = token.start[0]
    return start


def verified_blob_text(raw, blobs_by_path, path):
    body = raw.encode('utf-8') if isinstance(raw, str) else None
    if (body is None or len(body) > 1_000_000 or b'\0' in body
            or hashlib.sha1(b'blob ' + str(len(body)).encode() + b'\0' + body).hexdigest()
            != blobs_by_path.get(path)):
        return None
    return raw


def verified_numbered_source_range(source, lines):
    start, end, total = (source.get(key) for key in ('start_line', 'end_line', 'total_lines'))
    if (any(type(number) is not int for number in (start, end, total))
            or not 1 <= start <= end <= total == len(lines)
            or source.get('text') != '\n'.join(f'{number}: {lines[number-1]}'
                                             for number in range(start, end+1))):
        return None
    return start, end


def matches_complete_python_definition(source, raw, *, tree=None):
    definition = source.get('requested_definition')
    start, end = source.get('start_line'), source.get('end_line')
    if (source.get('requested_definition_complete') is not True
            or not isinstance(definition, dict)
            or any(type(definition.get(key)) is not int for key in ('start_line', 'end_line'))
            or definition.get('start_line') != start or definition.get('end_line') != end):
        return False
    return sum(
        1 for node in ast.walk(ast.parse(raw) if tree is None else tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        and node.name == definition.get('name') and node.end_lineno == end
        and _declaration_start_line(node, raw) == start
    ) == 1


def _explicit_definition_targets(request):
    targets = set()
    for marker in re.finditer(r"(?<![A-Za-z0-9_])definition[ \t]*\(", request):
        match = re.match(r"[ \t]*([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)?)[ \t]*\)",
                         request[marker.end():])
        if match is None:
            return None
        targets.add(match[1])
    return targets


def explicit_class_member_focus(request):
    """Two literal members next to one class request, never inferred methods.

    Keep the other prose/path restrictions for the existing verified readers.
    Whole-class, mixed-marker and explicit-range requests keep their old routes.
    """
    if not isinstance(request, str):
        return None
    request = request[:2000]
    if (re.findall(r"(?<![A-Za-z0-9_])(definition|references)[ \t]*\(", request)
            != ["definition"]
            or re.search(r"\blines?\s+\d|(?<!\d)\d{1,7}\s*[-–—]\s*\d{1,7}(?:\b|行)|之前|以前|之后|以后", request)):
        return None
    match = re.search(
        r"(?<![A-Za-z0-9_])definition[ \t]*\([ \t]*([A-Z][A-Za-z0-9_]{0,127})[ \t]*\)"
        r"[ \t]*([（(])([^()（）\r\n]{1,280})([）)])", request,
    )
    if match is None or {"(": ")", "（": "）"}[match[2]] != match[4]:
        return None
    focus = re.fullmatch(
        r"[ \t]*(?:重点|focus(?:[ \t]+on)?)[ \t]*[:：]?[ \t]*"
        r"([A-Za-z_][A-Za-z0-9_]{0,127})[ \t]*[/、,][ \t]*"
        r"([A-Za-z_][A-Za-z0-9_]{0,127})[ \t]*", match[3], re.IGNORECASE,
    )
    if focus is None or focus[1] == focus[2]:
        return None
    owner, members = match[1], (focus[1], focus[2])
    markers = " ".join(f"definition({owner}.{name})" for name in members)
    return {"owner": owner, "members": members,
            "request": request[:match.start()] + markers + request[match.end():]}


def _qualified_definition_alternative(request):
    """Recognize two spellings only; the pinned AST must still prove identity."""
    if re.findall(r"(?<![A-Za-z0-9_])(definition|references)[ \t]*\(", request) != [
        "definition", "definition"
    ]:
        return None
    targets = _explicit_definition_targets(request)
    if targets is None or len(targets) != 2:
        return None
    qualified = [name for name in targets if "." in name]
    if len(qualified) != 1 or qualified[0].split(".")[1] not in targets:
        return None
    return qualified[0]


def _contained_member_alternative(request):
    """A literal class OR its member may request the smaller declaration.

    Unlike two spellings of one function, these are not equal source ranges.
    The existing pinned AST reader must prove a unique direct class member;
    inheritance, conjunctions and unrelated targets remain unresolved.
    """
    markers = list(re.finditer(
        r"(?<![A-Za-z0-9_])(definition|references)[ \t]*\(", request
    ))
    if len(markers) != 2 or any(m[1] != "definition" for m in markers):
        return None
    targets = _explicit_definition_targets(request)
    if targets is None or len(targets) != 2:
        return None
    qualified = [name for name in targets if "." in name]
    if len(qualified) != 1:
        return None
    owner, _ = qualified[0].split(".")
    if owner not in targets or not re.fullmatch(r"[A-Z][A-Za-z0-9_]{0,127}", owner):
        return None
    closing = request.find(")", markers[0].end())
    if closing < 0 or not re.fullmatch(
        r"[ \t`]*(?:or|或|或者)[ \t`]*", request[closing + 1:markers[1].start()],
        re.IGNORECASE,
    ):
        return None
    return qualified[0]


def inherited_prefix_definition(packet, snapshot, sources, cached_source):
    """Reuse an already supplied complete prefix when a reread covers the target.

    Replace only the inherited broad window, never a new read. Both declarations
    must match pinned cached Git bytes and actual AST nodes. No new source slot,
    fetch, larger serialized source, receiver inference or verdict is supplied.
    """
    prior = packet.get('sources', []) if isinstance(packet, dict) else []
    if (not isinstance(prior, list) or not prior or not isinstance(sources, list)
            or not sources or sources[0] != prior[0] or not callable(cached_source)
            or not isinstance(snapshot, dict)):
        return None
    primary = prior[0]
    if (not isinstance(primary, dict) or primary.get('requested_definition') is not None
            or primary.get('truncated') is not True):
        return None
    repo, commit, url = packet.get('repo'), snapshot.get('commit'), primary.get('url')
    if not isinstance(repo, str) or not isinstance(commit, str) or not re.fullmatch(r'[0-9a-f]{40}', commit):
        return None
    prefix = f'https://raw.githubusercontent.com/{repo}/{commit}/'
    if not isinstance(url, str) or not url.startswith(prefix):
        return None
    path = unquote(url[len(prefix):])
    if (not isinstance(snapshot.get('files'), list) or not isinstance(snapshot.get('blobs'), dict)
            or path not in snapshot['files'] or not path.endswith('.py')):
        return None
    try:
        raw = verified_blob_text(cached_source(repo, commit, path), snapshot['blobs'], path)
        if raw is None:
            return None
        lines, tree = _physical_lines(raw), ast.parse(raw)

        def region(source, *, complete=False):
            if not isinstance(source, dict) or source.get('url') != url:
                return None
            bounds = verified_numbered_source_range(source, lines)
            if bounds is None or complete and not matches_complete_python_definition(source, raw, tree=tree):
                return None
            return bounds

        broad = region(primary)
        if broad is None:
            return None
        targets = [r for s in sources[1:8] if (r := region(s, complete=True)) is not None
                   and broad[0] <= r[0] <= r[1] <= broad[1]]
        choices = {}
        for source in prior[1:8]:
            bounds = region(source, complete=True)
            if (bounds is None or not bounds[0] < broad[0] <= bounds[1] < broad[1]
                    or bounds[1]-bounds[0] > broad[1]-broad[0]
                    or not any(bounds[1] < target[0] for target in targets)):
                continue
            replacement = dict(source, inherited_definition_reuse={
                'replaced_range': list(broad),
                'scope': 'Previously supplied complete prefix; target is reread separately. Not a new read or verdict.',
            })
            if all(len(json.dumps(replacement, ensure_ascii=ascii_mode).encode())
                   <= len(json.dumps(primary, ensure_ascii=ascii_mode).encode()) for ascii_mode in (False, True)):
                choices[bounds] = replacement
        return next(iter(choices.values())) if len(choices) == 1 else None
    except (OSError, ValueError, TypeError, SyntaxError, tokenize.TokenError, RecursionError, UnicodeError):
        return None


def retained_cited_definition(packet, snapshot, sources, analysis, cached_source):
    """Carry one small cited complete definition beside a fresh same-pin read.

    The cache must match the admitted Git blob and exact numbered AST region.
    This supplies prior code, never model prose, mutable reports or a new fetch.
    Ambiguous choices abstain; normal packet fitting and fresh-evidence dedup
    still apply at the caller.
    """
    if (not isinstance(packet, dict) or not isinstance(snapshot, dict)
            or not isinstance(analysis, dict) or not isinstance(sources, list)
            or not callable(cached_source)):
        return None
    repo, commit = packet.get("repo"), snapshot.get("commit")
    if (not isinstance(repo, str) or not isinstance(commit, str)
            or not re.fullmatch(r"[0-9a-f]{40}", commit)
            or not isinstance(snapshot.get("files"), list)
            or not isinstance(snapshot.get("blobs"), dict)):
        return None
    prefix = f"https://raw.githubusercontent.com/{repo}/{commit}/"
    supplied_urls = {s.get("url") for s in sources if isinstance(s, dict)}
    if not any(isinstance(url, str) and url.startswith(prefix) for url in supplied_urls):
        return None
    references = analysis.get("evidence")
    prior = packet.get("sources")
    if not isinstance(references, list) or not isinstance(prior, list):
        return None
    candidates = []
    for source in prior[:8]:
        if not isinstance(source, dict):
            continue
        url, text = source.get("url"), source.get("text")
        definition = source.get("requested_definition")
        if (not isinstance(url, str) or not url.startswith(prefix) or url in supplied_urls
                or not isinstance(text, str) or not isinstance(definition, dict)
                or source.get("requested_definition_complete") is not True):
            continue
        path = url[len(prefix):]
        if path not in snapshot["files"] or not path.endswith(".py"):
            continue
        try:
            if (len(text.encode("utf-8")) > 2048
                    or len(json.dumps(source, ensure_ascii=True).encode()) > 4096):
                continue
        except (TypeError, ValueError, UnicodeError):
            continue
        if any(isinstance(ref, dict) and ref.get("url") == url
               and isinstance(ref.get("quote"), str) and 1 <= len(ref["quote"]) <= 300
               and ref["quote"] in text for ref in references[:5]):
            candidates.append((source, path))
    if len(candidates) != 1:
        return None
    source, path = candidates[0]
    try:
        raw = verified_blob_text(cached_source(repo, commit, path), snapshot['blobs'], path)
        if (raw is None or verified_numbered_source_range(source, _physical_lines(raw)) is None
                or not matches_complete_python_definition(source, raw)):
            return None
    except (OSError, ValueError, TypeError, SyntaxError, tokenize.TokenError, RecursionError, UnicodeError):
        return None
    return dict(source, prior_definition_reuse={
        "scope": "Previously supplied cited definition, verified against the same pinned Git blob; not a new read or verdict.",
    })


def issue_definition_request(text):
    """One literal inline declaration name is a lexical target, not authority.

    Accept Class.method or an explicit no-argument function() spelling in at
    most 8 KiB of supplied report text. This reaches a report's bounded tail
    after environment details without scanning an unbounded original body.
    No prose-name guessing, argument evaluation, URL following or multi-owner
    selection. The source reader must establish a unique actual declaration
    in a pinned admitted tree file; a call spelling does not prove its owner.
    """
    if not isinstance(text, str):
        return None
    # Count bytes, not just characters, and never search a partial inline token
    # beyond the budget. Quoted source names remain untrusted lookup hints.
    try:
        bounded = text[:8192].encode('utf-8')[:8192].decode('utf-8', errors='ignore')
    except UnicodeEncodeError:
        return None
    targets = set()
    for match in re.finditer(
        r"(?<!`)`(?:"
        r"([A-Z][A-Za-z0-9_]{2,127}\.[a-z_][A-Za-z0-9_]{2,127})(?:\(\))?"
        r"|([A-Za-z_][A-Za-z0-9_]{2,127})\(\))`(?!`)",
        bounded,
    ):
        targets.add(match[1] or match[2])
    return f"definition({next(iter(targets))})" if len(targets) == 1 else None


def prefer_supplied_snapshot_source(sources, selected, repo, commit):
    """Prefer an already-supplied current-pin window of the selected exact path.

    Never relabel old bytes, choose another file, fetch or mutate a source. If
    the packet has no matching pin within its first eight items, preserve the
    original selection so callers keep their existing drift/URL abstention.
    """
    if not isinstance(selected, dict):
        return selected
    try:
        url = urlsplit(selected.get("url", ""))
        match = re.fullmatch(rf"/{re.escape(repo)}/[0-9a-f]{{40}}/(.+)", url.path)
        if (url.scheme != "https" or url.netloc != "raw.githubusercontent.com"
                or url.query or url.fragment or match is None):
            return selected
        target = f"/{repo}/{commit}/{match[1]}"
        for source in sources[:8]:
            if not isinstance(source, dict):
                continue
            candidate = urlsplit(source.get("url", ""))
            if (candidate.scheme == "https" and candidate.netloc == "raw.githubusercontent.com"
                    and candidate.path == target and not candidate.query and not candidate.fragment):
                return source
    except (TypeError, ValueError):
        pass
    return selected


def plain_qualified_definition_request(request):
    """Translate one leading literal Class.method request, never infer a target.

    Existing/malformed DSL keeps priority. This only selects source evidence;
    the pinned AST must still prove a unique class and direct method.
    """
    if not isinstance(request, str) or len(request) > 2000:
        return None
    if re.search(r"(?<![A-Za-z0-9_])(?:definition|references)[ \t]*\(", request):
        return None
    name = r"[A-Z][A-Za-z0-9_]{3,127}\.[a-z_][A-Za-z0-9_]{0,127}"
    literal = r"(?:`(" + name + r")`|(" + name + r"))"
    phrase = (
        r"(?:(?:读取|查看|请求|补充)[ \t]*" + literal + r"[ \t]*(?:的)?定义"
        r"|(?:Read|Inspect|Show|Request)[ \t]+" + literal + r"[ \t]+definition\b)"
    )
    leading = re.match(phrase, request)
    if leading is None:
        return None
    target = next(value for value in leading.groups() if value)
    # A second named receiver is not permission to pick one silently.
    names = set(re.findall(r"(?<![A-Za-z0-9_.])(" + name + r")(?![A-Za-z0-9_.])", request))
    if names != {target}:
        return None
    translated = f"definition({target})" + request[leading.end():]
    return translated if len(translated) <= 2000 else None


def single_qualified_definition_target(request):
    if not isinstance(request, str) or len(request) > 2000:
        return None
    if re.findall(r"(?<![A-Za-z0-9_])(definition|references)[ \t]*\(", request) != ["definition"]:
        return None
    targets = _explicit_definition_targets(request)
    if targets is None or len(targets) != 1:
        return None
    target = next(iter(targets))
    return target if re.fullmatch(r"[A-Z][A-Za-z0-9_]{3,127}\.[a-z_][A-Za-z0-9_]{0,127}", target) else None


def plain_caller_search_symbol(request):
    """One leading literal caller request, not an inferred identifier/binding."""
    if not isinstance(request, str):
        return None
    request = request[:2000]
    if re.search(r"(?<![A-Za-z0-9_])(?:definition|references)[ \t]*\(", request):
        return None  # Explicit DSL, including malformed markers, keeps priority.
    name = r"[A-Za-z_][A-Za-z0-9_]{3,127}"
    literal = r"(?:`(" + name + r")`|(" + name + r"))"
    phrase = (r"(?:(?:提供|查找|定位)[ \t]*" + literal
              + r"[ \t]*的(?:真实)?(?:生产)?调用(?:点|方)"
              + r"|(?:Find|Show|Locate)[ \t]+(?:production[ \t]+)?"
              + r"(?:callers|call sites)[ \t]+of[ \t]+" + literal
              + r"(?!://)(?=[\s,;:!?]|$|[.](?:\s|$)))")
    leading = re.match(phrase, request)
    if leading is None or re.match(
            r"[ \t]*(?:and|or|或|以及)\b", request[leading.end():]):
        return None
    names = {next(value for value in match.groups() if value)
             for match in re.finditer(phrase, request)}
    return next(iter(names)) if len(names) == 1 else None


def plain_cpp_source_search_symbol(request):
    """One leading explicit C++ source request, not an inferred call target."""
    if not isinstance(request, str):
        return None
    request = request[:2000]
    if re.search(r"(?<![A-Za-z0-9_])(?:definition|references)[ \t]*\(", request):
        return None
    name = r"[A-Za-z_][A-Za-z0-9_]{3,127}"
    literal = r"(?:`(" + name + r")`|(" + name + r"))"
    phrase = (
        r"(?:(?:请求|查看|读取|补充)[ \t]*C\+\+[ \t]+" + literal
        + r"[ \t]*的[^\r\n。；;!?]{0,80}?(?:实现|定义|源码)"
        + r"|(?:Request|Read|Inspect|Show)[ \t]+(?:the[ \t]+)?C\+\+[ \t]+"
        + r"(?:implementation|source|definition)[ \t]+of[ \t]+" + literal
        + r"(?=[ \t,;!?\r\n]|$|[.](?:\s|$)))"
    )
    leading = re.match(phrase, request)
    if leading is None or re.match(
            r"[ \t]*(?:and\b|or\b|或|以及)", request[leading.end():]):
        return None
    names = {next(value for value in match.groups() if value)
             for match in re.finditer(phrase, request)}
    return next(iter(names)) if len(names) == 1 else None


def requested_code_search_symbols(request):
    """Bounded lexical search keys, not a receiver or definition resolver.

    One/two explicit unqualified targets retain the existing query route.
    One/two Class.method definitions with the same capitalized owner search
    that owner once. Mixed, nested, malformed or competing owners abstain.
    A leading literal source/caller request also supplies one search key;
    this does not resolve a class, infer a filename or promise a complete body.
    """
    if not isinstance(request, str):
        return []
    request = request[:2000]
    markers = list(re.finditer(r"(?<![A-Za-z0-9_])(definition|references)[ \t]*\(", request))
    if not markers:
        native = plain_cpp_source_search_symbol(request)
        if native is not None:
            return [native]
        caller = plain_caller_search_symbol(request)
        if caller is not None:
            return [caller]
        # Models sometimes ask for a symbol's source without using the preferred
        # DSL. Accept an explicit leading request, not a CamelCase occurrence
        # in arbitrary prose. No URLs, qualified/nested names or case folding.
        name_pattern = r"[A-Z][A-Za-z0-9_]{3,127}"
        target = r"(?:`(" + name_pattern + r")`|(" + name_pattern + r"))"
        phrase = (
            r"(?:(?:请求|查看|读取|补充)[ \t]*" + target + r"[ \t]*(?:源码|定义)"
            r"|(?:Request|Inspect|Read|Show)[ \t]+" + target
            + r"[ \t]+(?:source|definition)\b)"
        )
        leading = re.match(phrase, request)
        if leading is None:
            return []
        matches = list(re.finditer(phrase, request))
        names = {next(value for value in match.groups() if value) for match in matches}
        if len(names) != 1:
            return []
        name = next(iter(names))
        return [name] if any(char.islower() for char in name) else []
    if not 1 <= len(markers) <= 2:
        return []
    names, owners = [], []
    for marker in markers:
        match = re.match(
            r"[ \t]*([A-Za-z_][A-Za-z0-9_-]{3,127})"
            r"(?:\.([A-Za-z_][A-Za-z0-9_]{0,127}))?[ \t]*\)",
            request[marker.end():],
        )
        if match is None:
            return []
        if match[2] is not None:
            if marker[1] != "definition" or not re.fullmatch(r"[A-Z][A-Za-z0-9_]{3,127}", match[1]):
                return []
            owners.append(match[1])
        else:
            names.append(match[1])
    if owners:
        return [owners[0]] if not names and len(set(owners)) == 1 else []
    return list(dict.fromkeys(names))


def cached_reference_binding_symbol(packet, snapshot, analysis, cached_source):
    """Prefer an explicitly requested class-instance binding as a search literal.

    Two unqualified references must name a unique cached module-level class and
    its single direct ``INSTANCE = Class(...)`` assignment. This is syntax, not
    a resolved receiver/call graph. No fetch, invented target or extra query.
    Rebinding, ambiguity, missing/drifted cache or mixed requests abstain.
    """
    request = analysis.get("next_check", "")
    symbols = requested_code_search_symbols(request)
    if (
        not callable(cached_source)
        or len(symbols) != 2
        or re.findall(r"(?<![A-Za-z0-9_])(definition|references)[ \t]*\(", request[:2000])
        != ["references", "references"]
    ):
        return None
    repo, commit = packet.get("repo"), snapshot.get("commit")
    if (
        not isinstance(repo, str)
        or not isinstance(commit, str)
        or not re.fullmatch(r"[0-9a-f]{40}", commit)
    ):
        return None
    prefix = f"/{repo}/{commit}/"
    paths, matches = set(), []
    for source in packet.get("sources", [])[:8]:
        if not isinstance(source, dict) or not isinstance(source.get("url"), str):
            continue
        url = urlsplit(source["url"])
        if (
            url.scheme != "https"
            or url.netloc != "raw.githubusercontent.com"
            or url.query
            or url.fragment
            or not url.path.startswith(prefix)
        ):
            continue
        path = unquote(url.path[len(prefix) :])
        if (
            path in paths
            or path not in snapshot.get("files", [])
            or not path.endswith(".py")
        ):
            continue
        paths.add(path)
        try:
            raw = cached_source(repo, commit, path)
            if not isinstance(raw, str) or len(raw.encode("utf8")) > 100_000:
                continue
            tree = ast.parse(raw)
        except (OSError, ValueError, SyntaxError, RecursionError):
            continue
        nodes = list(ast.walk(tree))
        classes = [n.name for n in tree.body if isinstance(n, ast.ClassDef)]
        imported = [
            a.asname or a.name.split(".")[0]
            for n in nodes
            if isinstance(n, (ast.Import, ast.ImportFrom))
            for a in n.names
        ]
        if "*" in imported:
            continue
        for node in tree.body:
            if not (
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and isinstance(node.value, ast.Call)
                and isinstance(node.value.func, ast.Name)
            ):
                continue
            binding, owner = node.targets[0].id, node.value.func.id
            if {binding, owner} != set(symbols) or classes.count(owner) != 1:
                continue
            stores = [
                n.id
                for n in nodes
                if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
            ]
            if (
                stores.count(binding) != 1
                or owner in stores
                or binding in imported
                or owner in imported
                or sum(
                    isinstance(n, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                    and n.name == owner
                    for n in nodes
                )
                != 1
                or any(isinstance(n, ast.arg) and n.arg in symbols for n in nodes)
                or any(
                    isinstance(n, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                    and n.name == binding
                    for n in nodes
                )
            ):
                continue
            matches.append((path, binding))
    return matches[0][1] if len(matches) == 1 else None


def cached_qualified_definition_path(
    packet, snapshot, analysis, cached_source, *, include_absent_owner=False,
):
    """Locate one explicit Python declaration in <=8 already-cached files.

    No fetch, import, execution, new path or receiver-resolution claim. Same-name
    variants may use the primary window's verified lexical owner, never packet
    order alone. An older cached revision can identify the same path only when
    its full Git blob equals the current snapshot and its numbered excerpt is
    exact. This does not retimestamp old evidence. Unqualified requests require
    a matching full Git blob and an actual class or top-level function declaration,
    not an import or receiver inference. Read budgets stay unchanged.
    With include_absent_owner=True, a requested member's absent literal name
    or a direct-member inventory may instead locate one verified cached class
    file. A longer method name can contain the requested spelling without
    declaring that member. This is not an implementation or inheritance claim.
    Body/pair/reference callers keep the declaration-only default.
    """
    request = analysis.get("next_check") if isinstance(analysis, dict) else None
    if not isinstance(request, str) or not callable(cached_source):
        return None
    request = request[:2000]
    alternative = (
        _qualified_definition_alternative(request)
        or _contained_member_alternative(request)
    )
    if (len(re.findall(r"(?<![A-Za-z0-9_])definition[ \t]*\(", request)) != 1
            and alternative is None):
        return None
    qualified = re.search(
        r"(?<![A-Za-z0-9_])definition[ \t]*\([ \t]*([A-Za-z_]\w{0,127})"
        r"\.([A-Za-z_]\w{0,127})[ \t]*\)", request
    )
    unqualified = re.search(
        r"(?<![A-Za-z0-9_])definition[ \t]*\([ \t]*([A-Za-z_][A-Za-z0-9_]{0,127})[ \t]*\)",
        request,
    )
    if qualified is None and (
        unqualified is None
        or re.findall(r"(?<![A-Za-z0-9_])(definition|references)[ \t]*\(", request) != ["definition"]
    ):
        return None
    repo, commit = packet.get("repo"), snapshot.get("commit")
    if (
        not isinstance(repo, str)
        or not isinstance(commit, str)
        or not re.fullmatch(r"[0-9a-f]{40}", commit)
    ):
        return None
    if qualified is None and (
        len(unqualified[1]) > 128 or not isinstance(snapshot.get("blobs"), dict)
    ):
        return None
    prefix = f"https://raw.githubusercontent.com/{repo}/{commit}/"
    files = set(snapshot.get("files", []))
    candidates = []
    reused = {}
    primary = packet.get("sources", [None])[0] if packet.get("sources") else None
    primary_path = None
    for source in packet.get("sources", [])[:8]:
        url = source.get("url") if isinstance(source, dict) else None
        if not isinstance(url, str):
            continue
        if url.startswith(prefix):
            path = unquote(url[len(prefix) :])
        else:
            older = re.fullmatch(
                re.escape(f"https://raw.githubusercontent.com/{repo}/")
                + r"([0-9a-f]{40})/([^?#%\\]+\.py)", url
            )
            if older is None or any(c.isspace() for c in url):
                continue
            old_commit, path = older.groups()
            start, end, total = (source.get(k) for k in ("start_line", "end_line", "total_lines"))
            if (path not in files or path in candidates
                    or any(type(n) is not int for n in (start, end, total))
                    or not 1 <= start <= end <= total
                    or not isinstance(source.get("text"), str)
                    or not isinstance(snapshot.get("blobs"), dict)):
                continue
            try:
                raw = cached_source(repo, old_commit, path)
                if not isinstance(raw, str) or len(raw) > 1_000_000 or '\0' in raw:
                    continue
                body = raw.encode('utf-8')
                blob = hashlib.sha1(b'blob '+str(len(body)).encode()+b'\0'+body).hexdigest()
                lines = _physical_lines(raw)
                if (len(body) > 1_000_000 or blob != snapshot['blobs'].get(path)
                        or len(lines) != total
                        or source['text'] != '\n'.join(
                            f'{n}: {lines[n-1]}' for n in range(start, end+1))):
                    continue
            except (OSError, ValueError, RecursionError):
                continue
            reused[path] = raw
        if path in files and path.endswith(".py") and path not in candidates:
            candidates.append(path)
            if source is primary:
                primary_path = path
    explicit_paths = [path for path in candidates if path in request]
    matches = []
    absent_owners = []
    anchored_primary = None
    for path in candidates:
        if explicit_paths and path not in explicit_paths:
            continue
        try:
            raw = reused[path] if path in reused else cached_source(repo, commit, path)
            if not isinstance(raw, str) or len(raw) > 1_000_000:
                continue
            if alternative is not None:
                body = raw.encode("utf-8")
                blobs = snapshot.get("blobs")
                literal_paths = re.findall(r"(?<![\w/])(?:[\w.-]+/)*[\w.-]+\.py(?![\w/])", request)
                if (len(body) > 1_000_000 or b"\0" in body or not isinstance(blobs, dict)
                        or hashlib.sha1(b"blob " + str(len(body)).encode() + b"\0" + body).hexdigest()
                        != blobs.get(path)
                        or any(p not in {path, path.rsplit("/", 1)[-1]} for p in literal_paths)):
                    continue
            if qualified is None:
                body = raw.encode("utf-8")
                literal_paths = re.findall(r"(?<![\w/])(?:[\w.-]+/)*[\w.-]+\.py(?![\w/])", request)
                if (len(body) > 1_000_000 or b"\0" in body
                        or hashlib.sha1(b"blob " + str(len(body)).encode() + b"\0" + body).hexdigest()
                        != snapshot.get("blobs", {}).get(path)
                        or any(p not in {path, path.rsplit("/", 1)[-1]} for p in literal_paths)):
                    continue
                tree = ast.parse(raw)
                functions = [node for node in tree.body
                             if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                             and node.name == unqualified[1]]
                if functions and any(len(
                    [p] if p in files else [f for f in files if f.endswith('/'+p)]
                ) != 1 for p in literal_paths):
                    continue
                # Factory functions can use class-style names. The verified AST,
                # not capitalization, identifies the requested declaration kind.
                declarations = [node for node in ast.walk(tree)
                                if isinstance(node, ast.ClassDef)
                                and node.name == unqualified[1]]
                declarations += functions
                if len(declarations) != 1:
                    continue
            lines = _physical_lines(raw)
            target = requested_function_window(lines, request)
            if (include_absent_owner is True and target is None and qualified is not None
                    and isinstance(snapshot.get("blobs"), dict)
                    and re.findall(r"(?<![A-Za-z0-9_])(definition|references)[ \t]*\(", request) == ["definition"]
                    and (absent_requested_identifiers(raw, request) == [qualified[2]]
                         or requested_member_inventory(lines, request) is not None)):
                body = raw.encode("utf-8")
                literal_paths = re.findall(r"(?<![\w/])(?:[\w.-]+/)*[\w.-]+\.py(?![\w/])", request)
                classes = [node for node in ast.walk(ast.parse(raw))
                           if isinstance(node, ast.ClassDef) and node.name == qualified[1]]
                if (len(body) <= 1_000_000 and b"\0" not in body and len(classes) == 1
                        and hashlib.sha1(b"blob " + str(len(body)).encode() + b"\0" + body).hexdigest()
                        == snapshot["blobs"].get(path)
                        and all(p in {path, path.rsplit("/", 1)[-1]} for p in literal_paths)):
                    absent_owners.append(path)
        except (OSError, ValueError, SyntaxError, RecursionError):
            continue
        if target is not None:
            matches.append(path)
            if (qualified is not None and not explicit_paths and isinstance(primary, dict)
                    and primary_path == path):
                # A request for another method of the class being inspected
                # should not drift to a same-named class in another backend.
                # Validate both the raw Git identity and the original lexical
                # anchor; supplied metadata alone cannot disambiguate a file.
                body = raw.encode("utf-8")
                blob = hashlib.sha1(b"blob " + str(len(body)).encode() + b"\0" + body).hexdigest()
                start, end = primary.get("start_line"), primary.get("end_line")
                owner = qualified[1]
                literal_paths = re.findall(r"(?<![\w/])(?:[\w.-]+/)*[\w.-]+\.py(?![\w/])", request)
                context = primary.get("python_definition_context")
                anchors = context.get("definitions", []) if isinstance(context, dict) else []
                if (blob != snapshot.get("blobs", {}).get(path)
                        or type(start) is not int or type(end) is not int
                        or not 1 <= start <= end <= len(lines)
                        or any(p not in {path, path.rsplit('/', 1)[-1]} for p in literal_paths)
                        or not isinstance(anchors, list)):
                    continue
                for anchor in anchors[:4]:
                    name = anchor.get("qualified_name") if isinstance(anchor, dict) else None
                    if not isinstance(name, str) or name.rsplit(".", 1)[0] != owner:
                        continue
                    declaration = requested_function_window(lines, f"definition({name})")
                    if (declaration is not None
                            and declaration["start_line"] == anchor.get("start_line")
                            and declaration["end_line"] == anchor.get("end_line")
                            and declaration["start_line"] <= end
                            and declaration["end_line"] >= start):
                        anchored_primary = path
                        break
    if len(matches) > 1 and anchored_primary in matches and alternative is None:
        return anchored_primary
    if not matches and len(absent_owners) == 1:
        return absent_owners[0]
    return matches[0] if len(matches) == 1 else None


def cached_long_definition_requests(packet, snapshot, analysis, cached_source):
    """One explicit cached method can use both ordinary source slots.

    Require a unique Git-blob-verified declaration fitting two120-line/9000-char
    windows. Do not displace explicit line/range requests, fetch a cache miss,
    execute source or label a fragment as the complete body. Short/large targets
    and mixed requests retain the old selectors.
    """
    request = analysis.get('next_check') if isinstance(analysis, dict) else None
    if not isinstance(request, str) or not callable(cached_source):
        return []
    if explicit_class_member_focus(request) is not None:
        return []
    request = request[:2000]
    if (re.findall(r'(?<![A-Za-z0-9_])(definition|references)[ \t]*\(', request) != ['definition']
            or re.search(r'\blines?\s+\d|(?<!\d)\d{1,7}\s*[-–—]\s*\d{1,7}(?:\b|行)|之前|以前|之后|以后', request)):
        return []
    cached = {}

    def verified(repo, commit, path):
        if path not in cached:
            cached[path] = None
            raw = cached_source(repo, commit, path)
            if isinstance(raw, str) and '\x00' not in raw:
                cached[path] = verified_blob_text(raw, snapshot.get('blobs', {}), path)
        return cached[path]

    path = cached_qualified_definition_path(packet, snapshot, analysis, verified)
    if path is None:
        return []
    literal_paths = re.findall(r'(?<![\w/])(?:[\w.-]+/)*[\w.-]+\.py(?![\w/])', request)
    if any(p not in {path, path.rsplit('/', 1)[-1]} for p in literal_paths):
        return []
    lines = _physical_lines(cached[path])
    target = requested_function_window(lines, request)
    if target is None or not 120 < target['end_line'] - target['start_line'] + 1 <= 240:
        return []
    expected = {n: f'{n}: {lines[n-1]}' for n in range(target['start_line'], target['end_line']+1)}
    shown = set()
    prefix = f"https://raw.githubusercontent.com/{packet['repo']}/{snapshot['commit']}/"
    for source in packet.get('sources', [])[:8]:
        url = source.get('url', '') if isinstance(source, dict) else ''
        if not isinstance(url, str) or not url.startswith(prefix) or unquote(url[len(prefix):]) != path:
            continue
        start, end = source.get('start_line'), source.get('end_line')
        text = source.get('text')
        if (type(start) is not int or type(end) is not int or not isinstance(text, str)
                or not 1 <= start <= end <= len(lines)):
            continue
        for number, rendered in zip(range(start, end+1), _physical_lines(text)):
            if number in expected and rendered == expected[number]:
                shown.add(number)
    if len(shown) == len(expected):
        return []
    requests = []
    for start in range(target['start_line'], target['end_line']+1, 120):
        end = min(start+119, target['end_line'])
        if len('\n'.join(expected[n] for n in range(start, end+1))) > 9000:
            return []
        requests.append(dict(path=path, start=start, max_lines=end-start+1))
    return requests


def newly_cached_definition_tail(packet, snapshot, analysis, source, cached_source):
    """Reuse the spare source slot after a normal read made a target available.

    Same verified 121..240-line family as the cached two-window selector. The
    existing prefix must be exact, and the whole remainder must fit one normal
    <=160-line/9000-character read. No fetch, extra source slot or complete-body
    label is introduced; unavailable/ambiguous/drifted/large inputs abstain.
    """
    if not isinstance(source, dict) or not callable(cached_source):
        return None
    memo = {}

    def read(repo, commit, path):
        key = repo, commit, path
        if key not in memo:
            memo[key] = cached_source(*key)
        return memo[key]

    augmented = {**packet, 'sources': [source, *packet.get('sources', [])[:7]]}
    try:
        requests = cached_long_definition_requests(augmented, snapshot, analysis, read)
        if len(requests) != 2:
            return None
        path = requests[0]['path']
        raw = read(packet['repo'], snapshot['commit'], path)
        lines = _physical_lines(raw)
        target = requested_function_window(lines, analysis['next_check'][:2000])
        start, end = source.get('start_line'), source.get('end_line')
        url = urlsplit(source.get('url', ''))
        if (url.scheme != 'https' or url.netloc != 'raw.githubusercontent.com'
                or url.query or url.fragment
                or unquote(url.path) != f"/{packet['repo']}/{snapshot['commit']}/{path}"
                or source.get('requested_definition_complete') is not False
                or source.get('total_lines') != len(lines)
                or target is None or target != source.get('requested_definition')
                or type(start) is not int or type(end) is not int
                or start != target['start_line'] or not start <= end < target['end_line']
                or source.get('text') != '\n'.join(f'{n}: {lines[n-1]}' for n in range(start, end+1))):
            return None
        remaining = target['end_line'] - end
        if not 1 <= remaining <= 160 or len('\n'.join(
            f'{n}: {lines[n-1]}' for n in range(end+1, target['end_line']+1)
        )) > 9000:
            return None
        return {'path': path, 'start': end+1, 'max_lines': remaining,
                'definition_fragment': dict(target)}
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return None


def literal_base_member_request(packet, snapshot, analysis, source, cached_source):
    """Offer a same-file base declaration in a spare ordinary read slot.

    Never resolve inheritance/MRO or substitute it for the missing child method.
    The reader keeps the child's inventory and verifies the separate base body.
    Only one literal, uniquely declared, unshadowed base and <=80 lines qualify.
    """
    if not isinstance(source, dict) or not callable(cached_source):
        return None
    request = analysis.get('next_check') if isinstance(analysis, dict) else None
    target = single_qualified_definition_target(request)
    if target is None or not isinstance(source.get('requested_member_inventory'), dict):
        return None
    repo, pin = packet.get('repo'), snapshot.get('commit')
    if not isinstance(repo, str) or not isinstance(pin, str) or not re.fullmatch(r'[0-9a-f]{40}', pin):
        return None
    prefix = f'https://raw.githubusercontent.com/{repo}/{pin}/'
    url = source.get('url')
    if not isinstance(url, str) or not url.startswith(prefix):
        return None
    path = url[len(prefix):]
    if (path not in snapshot.get('files', []) or not path.endswith('.py')
            or any(c in path for c in '?%#\\')):
        return None
    literal_paths = re.findall(r'(?<![\w/])(?:[\w.-]+/)*[\w.-]+\.py(?![\w/])', request)
    if any(p not in {path, path.rsplit('/', 1)[-1]} for p in literal_paths):
        return None
    try:
        raw = cached_source(repo, pin, path)
        if not isinstance(raw, str) or len(raw.encode()) > 1_000_000 or '\0' in raw:
            return None
        body = raw.encode()
        if hashlib.sha1(b'blob '+str(len(body)).encode()+b'\0'+body).hexdigest() != snapshot.get('blobs', {}).get(path):
            return None
        lines = _physical_lines(raw)
        inventory = requested_member_inventory(lines, request)
        start, end = source.get('start_line'), source.get('end_line')
        if (inventory is None or source['requested_member_inventory'] != inventory
                or type(start) is not int or type(end) is not int
                or not 1 <= start <= end <= len(lines)
                or source.get('total_lines') != len(lines)
                or source.get('text') != '\n'.join(f'{n}: {lines[n-1]}' for n in range(start, end+1))):
            return None
        tree = ast.parse(raw)
        owner, member = target.split('.')
        owners = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == owner]
        if len(owners) != 1:
            return None
        child = owners[0]
        if child.decorator_list or child.keywords or len(child.bases) != 1 or not isinstance(child.bases[0], ast.Name):
            return None
        base = child.bases[0].id
        bindings = [n for n in ast.walk(tree) if (
            isinstance(n, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == base
            or isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)) and n.id == base
            or isinstance(n, ast.alias) and (n.asname or n.name.split('.')[0]) == base
        )]
        if (len(bindings) != 1 or not isinstance(bindings[0], ast.ClassDef)
                or bindings[0] not in tree.body or bindings[0].lineno >= child.lineno
                or bindings[0].decorator_list or bindings[0].keywords):
            return None
        base_target = f'{base}.{member}'
        declaration = requested_function_window(lines, f'definition({base_target})')
        if declaration is None or declaration['end_line']-declaration['start_line']+1 > 80:
            return None
        if len('\n'.join(f'{n}: {lines[n-1]}' for n in range(
                declaration['start_line'], declaration['end_line']+1))) > 9000:
            return None
        # A body already visible in this read is not another observation.
        if start <= declaration['start_line'] <= declaration['end_line'] <= end:
            return None
        return dict(path=path, max_lines=80, request_hints=f'definition({base_target})',
                    literal_base_member_context=dict(requested=target, candidate=base_target,
                        class_line=child.lineno, base_class_line=bindings[0].lineno,
                        scope='Same-file literal base declaration only; not resolved inheritance, MRO, receiver binding or production reachability. Child inventory is retained separately.'))
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return None


def complete_definition_windows(sources):
    """Identify two numbered windows covering one bounded declaration for fitting.

    This is packing priority, not a new completeness/identity/runtime verdict.
    Missing, clipped, gapped, overlapping or differently named ranges abstain.
    """
    groups = {}
    for source in sources:
        if not isinstance(source, dict):
            continue
        target = source.get('requested_definition')
        if not isinstance(target, dict) or source.get('requested_definition_complete') is not False:
            continue
        if (not isinstance(source.get('url'), str) or not isinstance(target.get('name'), str)
                or not isinstance(source.get('text'), str)):
            continue
        first, last = target.get('start_line'), target.get('end_line')
        start, end = source.get('start_line'), source.get('end_line')
        if (any(type(n) is not int for n in (first, last, start, end))
                or not 120 < last-first+1 <= 240 or not first <= start <= end <= last):
            continue
        lines = source.get('text', '').splitlines()
        if len(lines) != end-start+1 or any(not text.startswith(f'{n}: ') for n, text in zip(range(start,end+1),lines)):
            continue
        key = source.get('url'), target.get('name'), first, last
        groups.setdefault(key, []).append(source)
    selected = []
    for (_, _, first, last), windows in groups.items():
        windows.sort(key=lambda s:s['start_line'])
        if (len(windows)==2 and windows[0]['start_line']==first
                and windows[1]['end_line']==last
                and windows[0]['end_line']+1==windows[1]['start_line']):
            selected.extend(windows)
    return selected


def cached_definition_pair_requests(packet, snapshot, analysis, cached_source):
    """Two explicit cached definitions replace two ordinary reads.

    Require unique same-owner methods, or two complete top-level functions of
    <=120 lines/9000 numbered characters each, in one observed verified file.
    No cache fill, receiver resolution or new source slot. Mixed, repeated,
    malformed, over-budget or unavailable targets retain the old fallback.
    """
    request = analysis.get("next_check") if isinstance(analysis, dict) else None
    if not isinstance(request, str) or not callable(cached_source):
        return []
    request = request[:2000]
    focused = explicit_class_member_focus(request)
    if focused is not None:
        request = focused["request"]
    markers = list(re.finditer(r"(?<![A-Za-z0-9_])(definition|references)[ \t]*\(", request))
    if len(markers) != 2 or any(marker[1] != "definition" for marker in markers):
        return []
    plain = [re.match(r"[ \t]*([a-z_][A-Za-z0-9_]{0,127})[ \t]*\)", request[m.end():])
             for m in markers]
    if all(plain):
        names = [match[1] for match in plain]
        if names[0] == names[1] or re.search(r"\blines?\s+\d|(?<!\d)\d{1,7}\s*[-–—]\s*\d{1,7}(?:\b|行)|之前|以前|之后|以后", request):
            return []
        repo, commit = packet.get("repo"), snapshot.get("commit")
        if not isinstance(repo, str) or not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
            return []
        prefix = f"https://raw.githubusercontent.com/{repo}/{commit}/"
        candidates, seen = [], set()
        literal_paths = re.findall(r"(?<![\w/])(?:[\w.-]+/)*[\w.-]+\.py(?![\w/])", request)
        for source in packet.get("sources", [])[:8]:
            url = source.get("url", "") if isinstance(source, dict) else ""
            if not isinstance(url, str) or not url.startswith(prefix):
                continue
            path = unquote(url[len(prefix):])
            if (path in seen or path not in snapshot.get("files", []) or not path.endswith(".py")
                    or any(p not in {path, path.rsplit("/", 1)[-1]} for p in literal_paths)):
                continue
            seen.add(path)
            try:
                raw = cached_source(repo, commit, path)
                if not isinstance(raw, str) or "\0" in raw:
                    continue
                body = raw.encode("utf8")
                if (len(body) > 1_000_000 or hashlib.sha1(b"blob " + str(len(body)).encode() + b"\0" + body).hexdigest()
                        != snapshot.get("blobs", {}).get(path)):
                    continue
                tree, lines = ast.parse(raw), _physical_lines(raw)
                requests = []
                for name in names:
                    nodes = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name]
                    if len(nodes) != 1:
                        break
                    start, end = _declaration_start_line(nodes[0], raw), nodes[0].end_lineno
                    if requested_function_window(lines, f"definition({name})") != dict(name=name, start_line=start, end_line=end):
                        break
                    if not 1 <= end-start+1 <= 120 or len("\n".join(f"{n}: {lines[n-1]}" for n in range(start, end+1))) > 9000:
                        break
                    requests.append(dict(path=path, max_lines=end-start+1,
                                         request_hints=f"definition({name})"))
                if len(requests) == 2:
                    candidates.append(requests)
            except (OSError, ValueError, SyntaxError, RecursionError):
                continue
        return candidates[0] if len(candidates) == 1 else []
    targets = []
    for marker in markers:
        match = re.match(
            r"[ \t]*([A-Z][A-Za-z0-9_]{3,127})"
            r"\.([A-Za-z_][A-Za-z0-9_]{0,127})[ \t]*\)",
            request[marker.end():],
        )
        if match is None:
            return []
        targets.append((match[1], match[2]))
    if targets[0][0] != targets[1][0] or targets[0] == targets[1]:
        return []
    cache = {}

    def verified(repo, commit, path):
        if path not in cache:
            cache[path] = None
            raw = cached_source(repo, commit, path)
            cache[path] = verified_blob_text(raw, snapshot.get('blobs', {}), path)
        return cache[path]

    paths = []
    for owner, method in targets:
        # Keep other prose/path restrictions, but give the old unique-target
        # resolver only this marker. The reader receives that exact target too.
        one = re.sub(r"(?<![A-Za-z0-9_])definition[ \t]*\([^)]*\)", "", request)
        one = f"definition({owner}.{method}) " + one
        paths.append(cached_qualified_definition_path(
            packet, snapshot, {"next_check": one}, verified,
        ))
    if paths[0] is None or paths[0] != paths[1]:
        return []
    if focused is not None:
        lines = _physical_lines(cache[paths[0]])
        for owner, method in targets:
            declaration = requested_function_window(lines, f"definition({owner}.{method})")
            if (declaration is None
                    or not 1 <= declaration['end_line']-declaration['start_line']+1 <= 80
                    or len('\n'.join(f'{n}: {lines[n-1]}' for n in range(
                        declaration['start_line'], declaration['end_line']+1))) > 9000):
                return []
    return [
        {"path": paths[0], "max_lines": 80,
         "request_hints": f"definition({owner}.{method})"}
        for owner, method in targets
    ]


def cached_definition_tail_request(packet, snapshot, analysis, cached_source):
    """Continue one explicitly re-requested, incomplete Python declaration.

    Only existing raw caches may establish the old window's identity. Its Git
    blob must equal the current tree's blob, including across revision changes.
    Read the next unread line, not the same declaration prefix. No network,
    body execution, extra source slot or completeness/reachability claim.
    """
    request = analysis.get("next_check") if isinstance(analysis, dict) else None
    if not isinstance(request, str) or not callable(cached_source):
        return None
    request = request[:2000]
    markers = re.findall(r"(?<![A-Za-z0-9_])(definition|references)[ \t]*\(", request)
    if markers != ["definition"] or re.search(r"\bbefore\s+line\b|之前|以前", request, re.IGNORECASE):
        return None
    repo = packet.get("repo")
    if (not isinstance(repo, str) or not isinstance(snapshot.get("commit"), str)
            or not re.fullmatch(r"[0-9a-f]{40}", snapshot["commit"])):
        return None
    matches, cached = {}, {}
    for source in packet.get("sources", [])[:8]:
        if (not isinstance(source, dict) or source.get("requested_definition_complete") is not False
                or source.get("truncated") is not True):
            continue
        try:
            url = urlsplit(source.get("url", ""))
            match = re.fullmatch(rf"/{re.escape(repo)}/([0-9a-f]{{40}})/(.+)", url.path)
            if (url.scheme != "https" or url.netloc != "raw.githubusercontent.com"
                    or url.query or url.fragment or match is None):
                continue
            revision, path = match[1], unquote(match[2])
            literal_paths = re.findall(r"(?<![\w/])(?:[\w.-]+/)*[\w.-]+\.py(?![\w/])", request)
            if any(p not in {path, path.rsplit("/", 1)[-1]} for p in literal_paths):
                continue
            blob = snapshot.get("blobs", {}).get(path)
            if (path not in snapshot.get("files", []) or not path.endswith(".py")
                    or not isinstance(blob, str) or not re.fullmatch(r"[0-9a-f]{40}", blob)):
                continue
            key = (revision, path)
            if key not in cached:
                cached[key] = cached_source(repo, revision, path)
            raw = cached[key]
            if not isinstance(raw, str) or len(raw.encode("utf-8")) > 1_000_000:
                continue
            data = raw.encode("utf-8")
            if hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest() != blob:
                continue
            lines = _physical_lines(raw)
            target = requested_function_window(lines, request)
            start, end, total = (source.get(k) for k in ("start_line", "end_line", "total_lines"))
            if (target is None or target != source.get("requested_definition")
                    or any(type(v) is not int for v in (start, end, total))
                    or not target["start_line"] <= start <= end < target["end_line"] <= total
                    or total != len(lines)):
                continue
            ranges = re.findall(r"(?:\blines?\s+|(?<!\d))(\d{1,7})\s*[-–—]\s*(\d{1,7})(?:\b|行)", request)
            if any(not target['start_line'] <= int(first) <= int(last) <= target['end_line']
                   or int(last) <= end for first, last in ranges):
                continue
            # Two fragments of this same declaration are one target. Start
            # after the furthest observed line; never claim the gap was read.
            candidate = {"path": path, "start": end + 1,
                         "max_lines": min(120, target["end_line"] - end)}
            if path not in matches or candidate["start"] > matches[path]["start"]:
                matches[path] = candidate
        except (OSError, ValueError, TypeError, RecursionError):
            continue
    return next(iter(matches.values())) if len(matches) == 1 else None


def requested_rust_fn_anchor(raw, request):
    """Locate one explicit unqualified Rust fn literal, not a parsed body.

    Comments/strings, macros, cfg branches and impl ownership are unresolved.
    Every repeated occurrence abstains, even if one is only documentation.
    """
    if not isinstance(raw, str) or len(raw) > 1_000_000 or not isinstance(request, str):
        return None
    request = request[:2000]
    markers = list(re.finditer(r"(?<![A-Za-z0-9_])definition[ \t]*\(", request))
    if len(markers) != 1:
        return None
    match = re.match(
        r"[ \t]*([A-Za-z_][A-Za-z0-9_]{0,127})[ \t]*\)",
        request[markers[0].end():],
    )
    if match is None:
        return None
    name = match[1]
    matches = re.finditer(
        rf"(?<!\w)fn[ \t]+{re.escape(name)}(?!\w)[ \t]*(?=[(<])", raw
    )
    first = next(matches, None)
    if first is None or next(matches, None) is not None:
        return None
    return {
        "literal": "fn " + name,
        "line": raw.count("\n", 0, first.start()) + 1,
        "scope": (
            "Unique requested Rust fn-name literal followed by ( or < in this "
            "pinned file, including comments/strings. Not a parsed definition, "
            "resolved impl owner, active cfg branch, macro expansion or complete body."
        ),
    }


def requested_native_literal_anchor(raw, request):
    """Locate one explicit C++ callable-name literal, not a parsed definition.

    Comments/generated strings and inactive branches are not resolved. Repeated
    occurrences abstain; no overload/owner/body inference or complete-body flag.
    """
    if not isinstance(raw, str) or len(raw) > 1_000_000 or not isinstance(request, str):
        return None
    request = request[:2000]
    markers = list(re.finditer(r"(?<![A-Za-z0-9_])definition[ \t]*\(", request))
    if len(markers) != 1:
        return None
    match = re.match(
        r"[ \t]*([A-Za-z_][A-Za-z0-9_]{0,127}"
        r"(?:::[A-Za-z_][A-Za-z0-9_]{0,127}){0,4})[ \t]*\)",
        request[markers[0].end():],
    )
    if match is None or len(match[1]) > 256:
        return None
    symbol = match[1]
    pattern = rf"(?<![\w:]){re.escape(symbol)}(?![\w:])\s*\("
    matches = re.finditer(pattern, raw)
    first = next(matches, None)
    if first is None or next(matches, None) is not None:
        return None
    return {
        "literal": symbol,
        "line": raw.count("\n", 0, first.start()) + 1,
        "scope": (
            "Unique explicitly requested callable-name literal followed by ( in this pinned "
            "C-family file, including comments/strings. Not a parsed definition, "
            "resolved owner, active preprocessor branch or complete body."
        ),
    }


def absent_requested_identifiers(raw, request):
    """Disclose missing literal names in already-read source, in any language.

    Do not silently substitute a spelling or infer a missing declaration. Even
    a comment/string occurrence prevents this conservative absence observation.
    Qualified requests test only their terminal identifier, not a binding.
    """
    if not isinstance(raw, str) or not isinstance(request, str):
        return []
    request = request[:2000]
    markers = list(re.finditer(r"(?<![A-Za-z0-9_])(?:definition|references)[ \t]*\(", request))
    names = []
    for marker in markers:
        match = re.match(
            r"[ \t]*([A-Za-z_][A-Za-z0-9_]{0,127}"
            r"(?:\.[A-Za-z_][A-Za-z0-9_]{0,127}){0,4})[ \t]*\)",
            request[marker.end():],
        )
        if match is None:
            return []
        name = match[1].rsplit(".", 1)[-1]
        if name not in names:
            names.append(name)
    if not 1 <= len(names) <= 2:
        return []
    return [name for name in names if name not in raw]


def requested_owner_declaration_observation(raw, request, source_url):
    """Report an unresolved local class lookup, not an unavailable runtime type."""
    target = single_qualified_definition_target(request)
    if target is None or not isinstance(raw, str):
        return None
    try:
        tree = ast.parse(raw)
    except (SyntaxError, ValueError, RecursionError):
        return None
    owner = target.split('.', 1)[0]
    if any(isinstance(node, ast.ClassDef) and node.name == owner for node in ast.walk(tree)):
        return None
    return {
        'requested': target,
        'source_url': source_url,
        'source_sha256': hashlib.sha256(raw.encode('utf-8')).hexdigest(),
        'local_class_declarations': 0,
        'scope': (
            'No class declaration with the requested owner name in this complete '
            'parsed pinned file. Imports, aliases, factories and runtime bindings '
            'remain unresolved. Not repository-wide absence, an unavailable '
            'method or a behavior verdict; no substitute definition was selected.'
        ),
    }


def identifier_absence_observation(raw, request, source_url):
    """Describe literal absence in one complete file, never a missing feature."""
    absent = absent_requested_identifiers(raw, request)
    if not absent:
        return None
    return {
        "identifiers": absent,
        "source_url": source_url,
        "source_sha256": hashlib.sha256(raw.encode("utf-8")).hexdigest(),
        "scope": (
            "These literal terminal names do not occur anywhere in this "
            "complete pinned file identified by source_url, not another source "
            "in the packet. This includes comments/strings, not just "
            "the visible window. Recheck historical or misspelled names; "
            "do not repeat the same lookup. Not repository-wide absence, "
            "missing functionality, declaration or binding resolution."
        ),
    }


def inherited_identifier_absence(packet, snapshot, sources, analysis, cached_source):
    """Reuse verified cached bytes to annotate an inherited primary excerpt.

    A different file selected for a missing definition does not settle the
    primary file. Retain its file-local observation without changing reads,
    source selection, hypotheses or the source text.
    """
    prior = packet.get("sources", []) if isinstance(packet, dict) else []
    if (not isinstance(prior, list) or not prior or not isinstance(sources, list)
            or not sources or sources[0] != prior[0] or not callable(cached_source)
            or not isinstance(snapshot, dict) or not isinstance(analysis, dict)):
        return None
    primary = sources[0]
    request = analysis.get("next_check")
    if (not isinstance(primary, dict) or primary.get("requested_identifier_absence") is not None
            or not absent_requested_identifiers("", request)):
        return None
    if any(isinstance(source, dict) and source.get("url") == primary.get("url")
           and source.get("requested_identifier_absence") is not None
           for source in sources[1:]):
        # A fresh same-file observation already carries its useful code window.
        return None
    repo, commit, url = packet.get("repo"), snapshot.get("commit"), primary.get("url")
    if (not isinstance(repo, str) or not isinstance(commit, str)
            or not re.fullmatch(r"[0-9a-f]{40}", commit)):
        return None
    prefix = f"https://raw.githubusercontent.com/{repo}/{commit}/"
    if not isinstance(url, str) or not url.startswith(prefix):
        return None
    path = unquote(url[len(prefix):])
    if (not isinstance(snapshot.get("files"), list) or not isinstance(snapshot.get("blobs"), dict)
            or path not in snapshot["files"]):
        return None
    raw = cached_source(repo, commit, path)
    body = raw.encode("utf-8") if isinstance(raw, str) else None
    if (body is None or len(body) > 1_000_000 or b"\0" in body
            or hashlib.sha1(b"blob " + str(len(body)).encode() + b"\0" + body).hexdigest()
            != snapshot["blobs"].get(path)):
        return None
    observation = identifier_absence_observation(raw, request, url)
    return {**primary, "requested_identifier_absence": observation} if observation else None


def requested_definition_inventory(lines, request, symbol):
    """Expose ambiguous Python declarations without selecting a receiver/body.

    Only an explicit unqualified definition(symbol) activates this advisory
    inventory. Its source is the already acquired exact file, not another read.
    """
    if not isinstance(symbol, str) or not re.fullmatch(
        r"[A-Za-z_][A-Za-z0-9_]{3,127}", symbol
    ):
        return None
    if not isinstance(request, str) or not re.search(
        rf"(?<![A-Za-z0-9_])definition[ \t]*\([ \t]*{re.escape(symbol)}[ \t]*\)",
        request[:2000],
    ):
        return None
    try:
        tree = ast.parse("\n".join(lines))
    except (SyntaxError, ValueError, RecursionError):
        return None
    declarations = (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    stack = [(tree, ())]
    matches = []
    while stack:
        node, owners = stack.pop()
        if isinstance(node, declarations):
            qualified = owners + (node.name,)
            if node.name == symbol:
                name = ".".join(qualified)
                # Do not admit an unbounded lexical owner into a model packet.
                if len(name) > 256:
                    return None
                matches.append(
                    {
                        "qualified_name": name,
                        "kind": type(node).__name__,
                        "declaration_line": node.lineno,
                        "end_line": node.end_lineno,
                    }
                )
            owners = qualified
        stack.extend((child, owners) for child in ast.iter_child_nodes(node))
    if len(matches) < 2:
        return None
    matches.sort(key=lambda item: item["declaration_line"])
    return {
        "symbol": symbol,
        "total_matches": len(matches),
        "candidates": matches[:8],
        "truncated": len(matches) > 8,
        "scope": (
            "Syntax-only declarations in this pinned Python file; locations may be "
            "outside the visible body window. Not receiver resolution, inheritance "
            "dispatch, callable identity or proof of unread implementation behavior."
        ),
    }


def requested_member_inventory(lines, request):
    """List direct methods when one explicitly requested member is undeclared.

    This is a bounded syntax inventory, never inherited/member lookup or an
    automatic substitute for the requested body. Assignment-based bindings and
    ambiguous owners abstain. The pinned file is already acquired by the caller.
    """
    if not isinstance(request, str):
        return None
    if re.findall(r"(?<![A-Za-z0-9_])(definition|references)[ \t]*\(", request[:2000]) != ["definition"]:
        return None
    targets = _explicit_definition_targets(request[:2000])
    if targets is None or len(targets) != 1:
        return None
    target = next(iter(targets))
    match = re.fullmatch(r"([A-Z][A-Za-z0-9_]{0,127})\.([A-Za-z_][A-Za-z0-9_]{0,127})", target)
    if match is None:
        return None
    try:
        tree = ast.parse("\n".join(lines))
    except (SyntaxError, ValueError, RecursionError):
        return None
    owner, member = match.groups()
    classes = [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef) and n.name == owner]
    if len(classes) != 1:
        return None
    cls = classes[0]
    functions = (ast.FunctionDef, ast.AsyncFunctionDef)
    pending, members = list(cls.body), []
    while pending:
        node = pending.pop()
        if isinstance(node, functions):
            if node.name == member:
                return None
            # Only direct methods belong in this inventory, not conditional
            # declarations whose execution has not been established.
            if node in cls.body:
                members.append(node)
            continue
        if isinstance(node, ast.ClassDef):
            if node.name == member:
                return None
            continue
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store) and node.id == member:
            return None
        pending.extend(ast.iter_child_nodes(node))
    if not members or any(len(n.name) > 128 for n in members):
        return None
    members.sort(key=lambda n: n.lineno)
    return {
        "requested": target,
        "class_line": cls.lineno,
        "total_direct_methods": len(members),
        "methods": [{"name": n.name, "declaration_line": n.lineno, "end_line": n.end_lineno}
                    for n in members[:16]],
        "truncated": len(members) > 16,
        "scope": (
            "Syntax-only direct method declarations in this pinned file. The requested "
            "member has no observed declaration here; inheritance, dynamic attributes, "
            "decorators and runtime dispatch are unresolved. Locations may be outside "
            "the visible source window. No replacement body or behavior verdict."
        ),
    }


def _typing_overload_implementation(tree, text, matches):
    """Recognize one top-level typing-overload family, without importing it.

    This selects only the implementation body, not its type signatures or
    runtime binding. Aliases, class/nested owners, interleaving, non-stub bodies
    and directly shadowed decorator imports stay ambiguous.
    """
    functions = (ast.FunctionDef, ast.AsyncFunctionDef)
    if (len(matches) < 2 or any(not isinstance(node, functions) or node not in tree.body
                               for node in matches)):
        return None
    positions = [tree.body.index(node) for node in matches]
    if positions != list(range(positions[0], positions[0] + len(matches))):
        return None
    implementation = matches[-1]
    if implementation.decorator_list or any(type(node) is not type(implementation) for node in matches):
        return None
    for stub in matches[:-1]:
        if (len(stub.decorator_list) != 1
                or not isinstance(stub.decorator_list[0], ast.Name)
                or stub.decorator_list[0].id != "overload" or len(stub.body) != 1):
            return None
        body = stub.body[0]
        if not (isinstance(body, ast.Pass)
                or isinstance(body, ast.Expr) and isinstance(body.value, ast.Constant)
                and body.value.value is Ellipsis):
            return None
    imports = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if alias.name == "*":
                    return None
                if (alias.asname or alias.name.split(".")[0]) == "overload":
                    imports.append((node, alias))
    if len(imports) != 1:
        return None
    origin, alias = imports[0]
    if (origin not in tree.body or tree.body.index(origin) >= positions[0]
            or not isinstance(origin, ast.ImportFrom)
            or origin.module != "typing" or origin.level or alias.name != "overload"):
        return None
    try:
        symbol = symtable.symtable(text, "<source>", "exec").lookup("overload")
    except (SyntaxError, ValueError, KeyError, RecursionError):
        return None
    return implementation if symbol.is_imported() and not symbol.is_assigned() else None


def requested_function_window(lines, request, *, module_scope=False):
    if not request:
        return None
    request = request[:2000]
    # Explicit syntax chooses the evidence target, not other API names in the
    # explanation. Reject malformed/multiple targets rather than silently
    # selecting a different function mentioned in prose.
    explicit = _explicit_definition_targets(request)
    if explicit is None:
        return None
    if module_scope and (len(explicit) != 1 or "." in next(iter(explicit))):
        return None
    if len(explicit) > 1:
        member = _contained_member_alternative(request)
        if member is not None:
            return requested_function_window(lines, f"definition({member})")
        if _qualified_definition_alternative(request) is None:
            return None
        windows = [requested_function_window(lines, f"definition({name})") for name in sorted(explicit)]
        return windows[0] if windows[0] is not None and windows[0] == windows[1] else None
    if explicit:
        request = next(iter(explicit))
    text = "\n".join(lines)
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return None
    qualified = set(re.findall(r"\b([A-Z][A-Za-z0-9_]*)\.([A-Za-z_]\w*)\b", request))
    if explicit and "." in request:
        qualified = {tuple(request.split("."))}
    functions = (ast.FunctionDef, ast.AsyncFunctionDef)
    if qualified:
        if len(qualified) != 1:
            return None
        owner, name = next(iter(qualified))
        classes = [node for node in ast.walk(tree) if isinstance(node, ast.ClassDef) and node.name == owner]
        if len(classes) != 1:
            return None
        matches = [node for node in classes[0].body if isinstance(node, functions) and node.name == name]
    else:
        names = explicit or set(re.findall(r"[A-Za-z_]\w{2,}", request))
        # Classes can contain the requested lifecycle evidence. Admit them only
        # for definition(Name), not incidental class names in free-form prose.
        # A same-name function/class remains ambiguous rather than guessing.
        declarations = functions + (ast.ClassDef,) if explicit else functions
        matches = [node for node in (tree.body if module_scope else ast.walk(tree))
                   if isinstance(node, declarations) and node.name in names]
    overload_stubs = 0
    if len(matches) != 1:
        node = _typing_overload_implementation(tree, text, matches) if explicit and not qualified else None
        if node is None:
            return None
        overload_stubs = len(matches) - 1
    else:
        node = matches[0]
    # AST decorator expressions may start inside a parenthesized @(...).
    start = _declaration_start_line(node, text)
    result = {"name": node.name, "start_line": start, "end_line": node.end_lineno}
    if module_scope:
        result["scope"] = "module"
    if overload_stubs:
        result["overload_stub_count"] = overload_stubs
    return result
