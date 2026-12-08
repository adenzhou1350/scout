"""Bounded source-discovery context additions, never an omission or verdict."""

import ast
import hashlib
import json
import re
import urllib.parse
from collections import Counter

from scout_source_order import CHANGE_WINDOW_POLICY, changed_envelope_windows


def contextual_python_test(context, repo, snapshot, path, source, primary):
    """Replace a header with one cached test directly calling a visible import.

    Literal AST import/call hints only, not binding, reachability or execution.
    Ambiguous tests and incomplete definitions preserve the ordinary window.
    Reuse the just-read file; never add a source fetch or exceed 70 lines.
    """
    reader = getattr(context, 'cached_source_text', None)
    commit, blob = snapshot.get('commit'), snapshot.get('blobs', {}).get(path)
    prefix = f'https://raw.githubusercontent.com/{repo}/{commit}/'
    if (not path.endswith('.py') or path not in snapshot.get('files', [])
            or not callable(reader) or source.get('url') != prefix + path
            or not isinstance(blob, str) or not re.fullmatch(r'[0-9a-f]{40}', blob)
            or not primary.get('url', '').startswith(prefix)):
        return source
    module = primary['url'][len(prefix):].removesuffix('.py').replace('/', '.')
    names = set(re.findall(r'(?m)^\s*(?:\d+:\s*)?def\s+([A-Za-z_]\w*)\s*\(', primary.get('text', '')))
    if not names:
        return source
    try:
        raw = reader(repo, commit, path)
        data = raw.encode('utf-8') if isinstance(raw, str) else None
        if (data is None or len(data) > 512 * 1024 or b'\0' in data
                or hashlib.sha1(b'blob ' + str(len(data)).encode() + b'\0' + data).hexdigest() != blob):
            return source
        tree = ast.parse(raw)
    except (OSError, ValueError, UnicodeError, SyntaxError, RecursionError):
        return source
    first, last = source.get('start_line'), source.get('end_line')
    if (type(first) is not int or type(last) is not int or not 1 <= first <= last
            or any(isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                   and node.name.startswith('test_')
                   and node.lineno <= last and node.end_lineno >= first
                   for node in tree.body)):
        return source
    imported = {alias.asname or alias.name for node in tree.body
                if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module == module
                for alias in node.names if alias.name in names}
    if not imported:
        return source
    tests = [node for node in tree.body
             if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
             and node.name.startswith('test_') and any(
                 isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
                 and call.func.id in imported for call in ast.walk(node))]
    if len(tests) != 1:
        return source
    test = tests[0]
    start = min([test.lineno, *(node.lineno for node in test.decorator_list)])
    if test.end_lineno - start >= 70:
        return source
    lines = raw.splitlines()
    end = test.end_lineno
    text = '\n'.join(f'{i+1}: {lines[i]}' for i in range(start-1, end))
    if len(text) > 9000:
        return source
    return {**source, 'text': text, 'start_line': start, 'end_line': end,
            'total_lines': len(lines), 'truncated': start > 1 or end < len(lines),
            'test_context': {'selection': 'UNIQUE_DIRECT_IMPORTED_CALL',
                             'test': test.name,
                             'scope': 'Cached lexical import and call, not binding, test execution or coverage proof.'}}


def contextual_audit_change(context, repo, snapshot, path, source, plan):
    """Label the original window's cached change provenance, never skip it.

    Verify both raw blobs and the actual numbered window before annotating.
    The envelope can contain unchanged interior lines; outside it does not
    exclude a new caller/contract effect. No network, new source text or selection.
    """
    if not isinstance(plan, dict) or plan.get('policy') != CHANGE_WINDOW_POLICY:
        return source
    reader = getattr(context, 'cached_source_text', None)
    commit, blob = snapshot.get('commit'), snapshot.get('blobs', {}).get(path)
    base, base_blob = plan.get('base_source_commit'), plan.get('base_blob')
    start, end, total = (source.get(k) for k in ('start_line', 'end_line', 'total_lines'))
    if (not callable(reader) or path not in snapshot.get('files', [])
            or any(not isinstance(v, str) or not re.fullmatch(r'[0-9a-f]{40}', v)
                   for v in (commit, blob, base, base_blob))
            or any(type(v) is not int for v in (start, end, total))
            or not 1 <= start <= end <= total):
        return source
    url = f'https://raw.githubusercontent.com/{repo}/{commit}/' + urllib.parse.quote(path, safe='/')
    if source.get('url') != url:
        return source
    try:
        before, after = reader(repo, base, path), reader(repo, commit, path)
        for raw, expected_blob, expected_sha in (
                (before, base_blob, plan.get('before_sha256')),
                (after, blob, plan.get('after_sha256'))):
            data = raw.encode('utf-8') if isinstance(raw, str) else None
            if (data is None or len(data) > 512 * 1024 or b'\0' in data
                    or hashlib.sha256(data).hexdigest() != expected_sha
                    or hashlib.sha1(b'blob ' + str(len(data)).encode() + b'\0' + data).hexdigest() != expected_blob):
                return source
    except (OSError, ValueError, UnicodeError):
        return source
    lines = after.splitlines()
    if len(lines) != total or source.get('text') != '\n'.join(
            f'{i+1}: {lines[i]}' for i in range(start-1, end)):
        return source
    actual = changed_envelope_windows(before, after, 2)
    keys = ('changed_new_start', 'changed_new_end', 'deletion_boundary')
    if (any(key not in actual for key in keys)
            or any(type(plan.get(key)) is not type(actual[key])
                   or plan[key] != actual[key] for key in keys)):
        return source
    first, last = actual['changed_new_start'], actual['changed_new_end']
    if actual['deletion_boundary']:
        relation = ('DELETION_BOUNDARY_IN_WINDOW' if start <= min(first, total) <= end
                    else 'OUTSIDE_DELETION_BOUNDARY')
    else:
        relation = ('OVERLAPS_CHANGE_ENVELOPE' if start <= last and end >= first
                    else 'OUTSIDE_CHANGE_ENVELOPE')
    # Match complete logical lines, including shifted and overlapping copies.
    # This locates literal text, not a definition, binding or behavior.
    base_text = '\n' + '\n'.join(before.splitlines()) + '\n'
    window_text = '\n' + '\n'.join(lines[start - 1:end]) + '\n'
    match = base_text.find(window_text)
    base_window = {'status': 'NO_LITERAL_MATCH'}
    if match >= 0:
        if base_text.find(window_text, match + 1) >= 0:
            base_window = {'status': 'AMBIGUOUS_LITERAL_MATCH'}
        else:
            old_start = base_text[:match].count('\n') + 1
            base_window = {'status': 'UNIQUE_LITERAL_MATCH',
                           'start_line': old_start, 'end_line': old_start + end - start}
    return {**source, 'source_change_context': {
        'base_source_commit': base, 'base_blob': base_blob, 'current_blob': blob,
        'window_start_line': start, 'window_end_line': end,
        'changed_new_start': first, 'changed_new_end': last, 'relation': relation,
        'base_window': base_window,
        'scope': 'Original cache-bound logical-line window. Envelope overlap is not an exact changed-line claim; outside is not a skip rule. Base matching is literal complete lines, not semantic or binding equality. New callers/contracts can affect unchanged code. No novelty, defect or runtime verdict.',
    }}


def contextual_audit_small_file_tail(context, repo, snapshot, path, source):
    """Pair a short Python file's cached remainder with its original prefix.

    No GET, source(), new path or larger per-view line/text limit. The caller
    must preserve both ranges during packet fitting before treating the other
    sequential window as delivered. Completeness is textual, not semantic.
    """
    reader = getattr(context, 'cached_source_text', None)
    commit = snapshot.get('commit')
    blob = snapshot.get('blobs', {}).get(path)
    end, total = (source.get(k) for k in ('end_line', 'total_lines'))
    if (not path.endswith('.py') or not callable(reader)
            or path not in snapshot.get('files', [])
            or not isinstance(commit, str) or not re.fullmatch(r'[0-9a-f]{40}', commit)
            or not isinstance(blob, str) or not re.fullmatch(r'[0-9a-f]{40}', blob)
            or type(source.get('start_line')) is not int or source['start_line'] != 1
            or type(end) is not int or not 1 <= end <= 160
            or type(total) is not int or not 120 < total <= 240
            or not 0 < total - end <= 160):
        return None
    url = f'https://raw.githubusercontent.com/{repo}/{commit}/' + urllib.parse.quote(path, safe='/')
    if source.get('url') != url:
        return None
    try:
        raw = reader(repo, commit, path)
        data = raw.encode('utf-8') if isinstance(raw, str) else None
    except (OSError, ValueError, UnicodeError):
        return None
    if (data is None or len(data) > 512 * 1024 or b'\0' in data
            or hashlib.sha1(b'blob ' + str(len(data)).encode() + b'\0' + data).hexdigest() != blob):
        return None
    lines = raw.splitlines()
    prefix = '\n'.join(f'{i+1}: {lines[i]}' for i in range(end)) if len(lines) == total else None
    tail = '\n'.join(f'{i+1}: {lines[i]}' for i in range(end, total)) if prefix is not None else ''
    if (source.get('text') != prefix or not tail
            or len(prefix.encode()) > 9000 or len(tail.encode()) > 9000
            or len((prefix + '\n' + tail).encode()) > 12000):
        return None
    return {'url': url, 'text': tail, 'start_line': end+1, 'end_line': total,
            'total_lines': total, 'truncated': True,
            'cached_file_identity': {'git_blob': blob, 'sha256': hashlib.sha256(data).hexdigest()},
            'scope': 'Contiguous cached remainder of this pinned short file; not caller, backend, native-test or defect evidence.'}


def contextual_audit_tests(context, repo, snapshot, path, source):
    """One cached Rust inline-test window instead of a basename-only companion.

    This is a literal retrieval hint, not a Rust parser: cfg activity, macros,
    comments/strings, binding, completeness and test execution are unresolved.
    Preserve the original window and existing 70-line optional-source budget.
    Missing/mismatched cache leaves ordinary companion selection unchanged.
    """
    commit, blob = snapshot.get("commit"), snapshot.get("blobs", {}).get(path)
    reader = getattr(context, "cached_source_text", None)
    if (not path.endswith(".rs") or path not in snapshot.get("files", [])
            or not callable(reader) or not isinstance(commit, str)
            or not re.fullmatch(r"[0-9a-f]{40}", commit)
            or not isinstance(blob, str) or not re.fullmatch(r"[0-9a-f]{40}", blob)):
        return None
    url = (f"https://raw.githubusercontent.com/{repo}/{commit}/"
           + urllib.parse.quote(path, safe="/"))
    if source.get("url") != url:
        return None
    try:
        raw = reader(repo, commit, path)
        data = raw.encode("utf-8") if isinstance(raw, str) else None
    except (OSError, ValueError, UnicodeEncodeError):
        return None
    if (data is None or len(data) > 512 * 1024 or b"\0" in data
            or hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest() != blob):
        return None
    lines = raw.splitlines()
    start, end, total = (source.get(key) for key in ("start_line", "end_line", "total_lines"))
    if (any(type(value) is not int for value in (start, end, total))
            or not 1 <= start <= end <= total or total != len(lines)
            or source.get("text") != "\n".join(
                f"{i + 1}: {lines[i]}" for i in range(start - 1, end))):
        return None
    modules = list(re.finditer(r"(?m)^#\[cfg\(test\)\][ \t]*\r?\nmod tests[ \t]*\{", raw))
    if len(modules) != 1:
        return None
    # Conventional top-level trailing module only; ambiguous layouts abstain.
    tail = raw[modules[0].end():]
    if re.search(r"(?m)^\S", tail.rstrip().removesuffix("}")):
        return None
    tests = list(re.finditer(r"(?m)^[ \t]+#\[test\][ \t]*\r?\n[ \t]+(?:async[ \t]+)?fn[ \t]+([A-Za-z_]\w*)[ \t]*\(", tail))
    if not tests:
        return None
    module_line = raw.count("\n", 0, modules[0].start()) + 1
    if start >= module_line:
        return None
    visible_implementation = "\n".join(lines[start - 1:min(end, module_line - 1)])
    names = set(re.findall(r"\bfn[ \t]+([A-Za-z_]\w{3,})[ \t]*(?:<|\()", visible_implementation))
    selected = min(tests, key=lambda match: (
        -sum(match[1] == name or match[1].startswith(name + "_") for name in names),
        match.start(),
    ))
    first = raw.count("\n", 0, modules[0].end() + selected.start()) + 1
    last = min(total, first + 69)
    if start <= first <= last <= end:
        return None
    text = "\n".join(f"{i + 1}: {lines[i]}" for i in range(first - 1, last))
    if len(text) > 9000:
        return None
    return dict(url=url, text=text, start_line=first, end_line=last,
                total_lines=total, truncated=first > 1 or last < total,
                inline_test_hint=dict(name=selected[1], scope=(
                    "Literal same-file cfg(test)/test-name hint; not execution, "
                    "active cfg, parsed binding or complete behavioral coverage.")))


def contextual_audit_owners(context, repo, commit, path, source):
    """Label Python window ownership from pinned cached bytes, without fetching.

    A window can begin inside one function and end inside another. Names and
    full-file AST ranges help distinguish them without copying their bodies or
    claiming that a lexical definition proves runtime dispatch or reachability.
    The range is explicitly the original window if packet fitting trims later.
    Under the four-definition cap, retain the innermost owners of both window
    edges before filling with earlier overlaps. This is not a body extension.
    """
    start, end, total = (source.get(key) for key in
                         ("start_line", "end_line", "total_lines"))
    if not (path.endswith(".py")
            and all(type(value) is int for value in (start, end, total))
            and 1 <= start <= end <= total):
        return source
    url = (f"https://raw.githubusercontent.com/{repo}/{commit}/"
           + urllib.parse.quote(path, safe="/"))
    key, load = getattr(context, "_cache_path", None), getattr(context, "_load", None)
    if source.get("url") != url or not callable(key) or not callable(load):
        return source
    cached = load(key("raw", [repo, commit, path]))
    raw = cached.get("text") if isinstance(cached, dict) and cached.get("url") == url else None
    if not isinstance(raw, str) or len(raw.encode("utf-8")) > 1_000_000:
        return source
    lines = raw.splitlines()
    if len(lines) != total or source.get("text") != "\n".join(
        f"{i + 1}: {lines[i]}" for i in range(start - 1, end)
    ):
        return source
    try:
        tree = ast.parse(raw)
    except (SyntaxError, ValueError, RecursionError):
        return source
    definitions, omitted = [], False
    boundary_owners = {}
    stack = [(tree, "")]
    while stack:
        node, prefix = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            name = prefix + node.name
            first, last = node.lineno, node.end_lineno
            if last < start or first > end:
                continue
            if not isinstance(node, ast.ClassDef):
                if len(name.encode("utf-8")) <= 128:
                    definition = {"qualified_name": name,
                                  "start_line": first, "end_line": last}
                    if len(definitions) < 4:
                        definitions.append(definition)
                    else:
                        omitted = True
                    for edge in (start, end):
                        previous = boundary_owners.get(edge)
                        if first <= edge <= last and (
                            previous is None or last - first
                            < previous["end_line"] - previous["start_line"]
                        ):
                            boundary_owners[edge] = definition
                else:
                    omitted = True
            prefix = name + "."
        stack.extend((child, prefix) for child in reversed(list(ast.iter_child_nodes(node))))
    if not definitions:
        return source
    # At most two edge owners plus the original four candidates are retained;
    # do not accumulate full-file metadata or acquire any extra source text.
    selected = []
    for definition in (*boundary_owners.values(), *definitions):
        if definition not in selected and len(selected) < 4:
            selected.append(definition)
    definitions = sorted(selected, key=lambda item: (
        item["start_line"], -item["end_line"], item["qualified_name"]))
    return {**source, "python_definition_context": {
        "window_start_line": start, "window_end_line": end,
        "definitions": definitions, "omitted": omitted,
        "scope": "Lexical ownership of the original window, not runtime dispatch or complete bodies.",
    }}


def contextual_constructor_hint(context, repo, commit, path, source):
    """Locate an omitted same-class constructor for a visible factory return.

    Optional cached declaration metadata, never a runtime call-graph edge or
    constructor body. The final emitter must use spare capacity only.
    """
    start, end, total = (source.get(k) for k in ("start_line", "end_line", "total_lines"))
    reader = getattr(context, "cached_source_text", None)
    text = source.get("text")
    url = f"https://raw.githubusercontent.com/{repo}/{commit}/" + urllib.parse.quote(path, safe="/")
    if (not path.endswith(".py") or source.get("url") != url or not callable(reader)
            or not isinstance(text, str) or "return" not in text
            or any(type(v) is not int for v in (start, end, total))
            or not 1 <= start <= end <= total):
        return source
    try:
        raw = reader(repo, commit, path)
        if not isinstance(raw, str) or len(raw.encode("utf-8")) > 1_000_000:
            return source
        lines = raw.splitlines()
        expected = "\n".join(f"{i+1}: {lines[i]}" for i in range(start-1, end)) if len(lines) == total else ""
        visible_end = end
        if text != expected:
            # Packet fitting may clip the final numbered line. Only preceding
            # complete lines may establish a visible return; never infer the
            # missing suffix or change the supplied text/range.
            if (not isinstance(text, str) or not text or not expected.startswith(text)
                    or source.get("truncated") is not True
                    or len(text.splitlines()) != end-start+1):
                return source
            visible_end -= 1
        if len(lines) != total:
            return source
        tree = ast.parse(raw)
    except (OSError, ValueError, SyntaxError, RecursionError):
        return source
    class_names = Counter(n.name for n in ast.walk(tree) if isinstance(n, ast.ClassDef))
    for cls in (n for n in tree.body if isinstance(n, ast.ClassDef)):
        if (class_names[cls.name] != 1 or cls.keywords or cls.decorator_list
                or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,110}", cls.name)):
            continue
        methods = [n for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
        method_names = Counter(n.name for n in methods)
        constructors = [n for n in methods if n.name == "__init__"]
        if (len(constructors) != 1 or not isinstance(constructors[0], ast.FunctionDef)
                or any(n.name == "__new__" for n in methods)
                or not (constructors[0].end_lineno < start or constructors[0].lineno > end)):
            continue
        constructor = constructors[0]
        for factory in methods:
            parameters = factory.args.posonlyargs + factory.args.args
            if (not isinstance(factory, ast.FunctionDef) or not parameters or len(factory.decorator_list) != 1
                    or not isinstance(factory.decorator_list[0], ast.Name)
                    or factory.decorator_list[0].id != "classmethod"
                    or method_names[factory.name] != 1):
                continue
            parameter = parameters[0].arg
            if any((isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del))
                    and n.id == parameter)
                   or (isinstance(n, (ast.Global, ast.Nonlocal)) and parameter in n.names)
                   or (isinstance(n, ast.ExceptHandler) and n.name == parameter)
                   or (isinstance(n, (ast.FunctionDef, ast.ClassDef)) and n is not factory
                       and n.name == parameter) for n in ast.walk(factory)):
                continue
            pending = list(reversed(factory.body))
            while pending:
                node = pending.pop()
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                    continue
                if (isinstance(node, ast.Return) and isinstance(node.value, ast.Call)
                        and isinstance(node.value.func, ast.Name) and node.value.func.id == parameter
                        and start <= node.lineno <= node.end_lineno <= visible_end):
                    hint = {
                        "factory": cls.name + "." + factory.name,
                        "visible_return_line": node.lineno,
                        "declared_constructor": {"qualified_name": cls.name + ".__init__",
                                                 "start_line": constructor.lineno,
                                                 "end_line": constructor.end_lineno},
                        "definition_request": f"definition({cls.name}.__init__)",
                        "scope": "Same-file lexical candidate for a visible classmethod return; not runtime dispatch, subclass binding, body evidence or a defect verdict.",
                    }
                    if len(json.dumps(hint).encode("utf-8")) <= 640:
                        return {**source, "python_construction_hint": hint}
                pending.extend(reversed(list(ast.iter_child_nodes(node))))
    return source


def contextual_audit_header(context, repo, commit, path, source):
    """Extend an import-only Python prefix within the existing 160-line cap.

    Inspect only already-cached immutable bytes. Retain every numbered original
    line; imports can have side effects and export compatibility bugs. Do not
    change sweep/seen keys or apply this to explicit follow-up selectors. A
    syntax/identity/budget uncertainty keeps ordinary discovery unchanged.
    """
    end, total = source.get("end_line"), source.get("total_lines")
    if not (
        path.endswith(".py")
        and source.get("start_line") == 1
        and type(end) is int and 1 <= end <= 120
        and type(total) is int and end < total
        and isinstance(source.get("text"), str) and source["text"]
    ):
        return source
    cached = getattr(context, "cached_source_text", None)
    if callable(cached):
        raw = cached(repo, commit, path)
    else:
        # Compatibility with the existing PublicContext cache before the
        # optional reference-hint reader was introduced. No cache fill/GET.
        key = getattr(context, "_cache_path", None)
        load = getattr(context, "_load", None)
        if not callable(key) or not callable(load):
            return source
        record = load(key("raw", [repo, commit, path]))
        raw = record.get("text") if (
            isinstance(record, dict) and record.get("url") == source.get("url")
        ) else None
    if not isinstance(raw, str) or len(raw.encode("utf-8")) > 1_000_000:
        return source
    lines = raw.splitlines()
    if len(lines) != total or source["text"] != "\n".join(
        f"{i + 1}: {lines[i]}" for i in range(end)
    ):
        return source
    try:
        tree = ast.parse(raw)
    except (SyntaxError, ValueError, RecursionError):
        return source
    first = next((node for node in tree.body if not (
        isinstance(node, (ast.Import, ast.ImportFrom))
        or isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    )), None)
    # Don't extend an actual implementation, export assignment, capability
    # probe, or side-effect call; nor a forwarding-only file with no next body.
    if first is None or not end < first.lineno <= 160:
        return source
    expanded_end = min(160, total)
    text = "\n".join(f"{i + 1}: {lines[i]}" for i in range(expanded_end))
    # Match PublicContext's 9,000-character excerpt cap. Do not call source():
    # even a raw-cache hit could revalidate repository visibility over network.
    # A larger packet that would clip the retained prefix/body is not helpful.
    if len(text) > 9000:
        return source
    return {**source, "text": text, "end_line": expanded_end,
            "truncated": expanded_end < total}


def contextual_audit_boundaries(context, repo, commit, path, source):
    """Complete small Python edge functions without removing original lines.

    Cached lexical context only, not a resolved caller or execution result.
    The caller must retain the original source when the complete final packet
    cannot fit; never trim other evidence to make this optional addition fit.
    """
    start, end, total = (source.get(key) for key in
                         ("start_line", "end_line", "total_lines"))
    reader = getattr(context, "cached_source_text", None)
    url = (f"https://raw.githubusercontent.com/{repo}/{commit}/"
           + urllib.parse.quote(path, safe="/"))
    if (not path.endswith(".py") or source.get("url") != url
            or not callable(reader)
            or any(type(value) is not int for value in (start, end, total))
            or not 1 <= start <= end <= total or end - start >= 160):
        return source
    try:
        raw = reader(repo, commit, path)
        size = len(raw.encode("utf-8")) if isinstance(raw, str) else None
    except (OSError, ValueError):
        return source
    if size is None or size > 1_000_000:
        return source
    lines = raw.splitlines()
    if len(lines) != total or source.get("text") != "\n".join(
        f"{i + 1}: {lines[i]}" for i in range(start - 1, end)
    ):
        return source
    try:
        tree = ast.parse(raw)
    except (SyntaxError, ValueError, RecursionError):
        return source
    owners = {}
    stack = [(tree, "")]
    while stack:
        node, prefix = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            name = prefix + node.name
            if not isinstance(node, ast.ClassDef):
                first = min([node.lineno, *(d.lineno for d in node.decorator_list)])
                last = node.end_lineno
                for edge in (start, end):
                    previous = owners.get(edge)
                    if first <= edge <= last and (
                        previous is None or last - first
                        < previous["end_line"] - previous["start_line"]
                    ):
                        owners[edge] = {"qualified_name": name,
                                        "start_line": first, "end_line": last}
            prefix = name + "."
        stack.extend((child, prefix) for child in ast.iter_child_nodes(node))
    if not owners or any(len(item["qualified_name"].encode("utf-8")) > 128
                         for item in owners.values()):
        return source
    left = min(start, *(item["start_line"] for item in owners.values()))
    right = max(end, *(item["end_line"] for item in owners.values()))
    if (left, right) == (start, end) or right - left >= 160:
        return source
    text = "\n".join(f"{i + 1}: {lines[i]}" for i in range(left - 1, right))
    if len(text) > 9000:
        return source
    completed = [item for item in owners.values()
                 if item["start_line"] < start or item["end_line"] > end]
    completed = sorted({item["qualified_name"]: item for item in completed}.values(),
                       key=lambda item: item["start_line"])
    return {**source, "text": text, "start_line": left, "end_line": right,
            "truncated": left > 1 or right < total,
            "python_edge_context": {
                "original_start_line": start, "original_end_line": end,
                "definitions": completed,
                "scope": "Cached lexical edge bodies; not runtime binding or caller reachability.",
            }}
