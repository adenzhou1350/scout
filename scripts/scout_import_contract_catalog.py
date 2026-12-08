"""Draft cross-file questions from verified Python source, without executing it.

Direct ``from ... import function`` calls form the initial questions. A short
callee's single private same-module implementation may accompany that callee.
These lexical observations are not runtime binding, supported model reachability
or coverage proof. The caller must still select this catalog explicitly.
"""

import ast
from collections import Counter, defaultdict
import hashlib
import json
import re
from urllib.parse import quote


FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
MAX_FILE_BYTES = 131072
MAX_SOURCE_BYTES = 16 * 1024 * 1024
MAX_FILES = 512
MAX_FUNCTION_LINES = 158


def validate_intake(spec):
    value = spec.get('import_contract_intake')
    if value is None:
        return None
    if (not isinstance(value, dict) or set(value) != {'test_prefixes', 'package_roots'}
            or not isinstance(value['test_prefixes'], list)
            or not 1 <= len(value['test_prefixes']) <= 8
            or not isinstance(value['package_roots'], dict)
            or not 1 <= len(value['package_roots']) <= 4):
        raise ValueError('import contract intake needs explicit test prefixes and package roots')
    for prefix in value['test_prefixes']:
        if not isinstance(prefix,str) or not prefix.endswith('/') or not _safe_path(prefix+'anchor.py'):
            raise ValueError('unsafe import contract test prefix')
    for name, root in value['package_roots'].items():
        if (not isinstance(name,str) or not re.fullmatch(r'[A-Za-z_]\w*',name)
                or not isinstance(root,str) or not _safe_path(root+'/__init__.py')):
            raise ValueError('unsafe import contract package root')
    return value


def import_evidence(draft, sources, repo, commit):
    """Numbered observed import statements; no invisible alias-resolution claim."""
    if (not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+',repo)
            or not re.fullmatch('[0-9a-f]{40}',commit)):
        raise ValueError('imports need a public repository and immutable revision')
    selected = defaultdict(set)
    for edge in draft['production']+[draft['test']]:
        if edge['binding_scope'] == 'module':
            selected[edge['caller_path']].update(range(edge['import_line'],edge['import_end_line']+1))
    result = []
    for path, numbers in sorted(selected.items()):
        lines = sources[path].splitlines()
        chosen = sorted(numbers)[:32]
        numbered = '\n'.join(f'{i}: {lines[i-1]}' for i in chosen)
        if not chosen:
            continue
        clipped = len(numbered)>2000 or len(chosen)<len(numbers)
        result.append({'url':f'https://raw.githubusercontent.com/{repo}/{commit}/'+quote(path,safe='/'),
                       'text':numbered[:2000], 'truncated':clipped,
                       'noncontiguous_import_excerpt':True,
                       'import_scope':'Observed numbered import statements only; not runtime binding or executed coverage.'})
    return result


def _safe_path(path):
    return (isinstance(path, str) and len(path) <= 512 and path.endswith('.py')
            and all(part not in {'', '.', '..'} for part in path.split('/'))
            and not any(c in path for c in '\\:*?[]')
            and not any(ord(c) < 32 or ord(c) == 127 for c in path))


class Bindings(ast.NodeVisitor):
    """Scope-local writes; conservative for comprehensions and dynamic code."""

    def __init__(self, body, arguments=None):
        self.names = defaultdict(list)
        self.blocked = set()
        self.dynamic = False
        if arguments is not None:
            args = arguments.posonlyargs + arguments.args + arguments.kwonlyargs
            args += [x for x in (arguments.vararg, arguments.kwarg) if x is not None]
            for arg in args:
                self.names[arg.arg].append(arg)
        for node in body:
            self.visit(node)

    def visit_Name(self, node):
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            self.names[node.id].append(node)

    def visit_ImportFrom(self, node):
        for alias in node.names:
            if alias.name == '*':
                self.dynamic = True
            else:
                self.names[alias.asname or alias.name].append(node)

    def visit_Import(self, node):
        for alias in node.names:
            self.names[alias.asname or alias.name.split('.')[0]].append(node)

    def visit_FunctionDef(self, node):
        self.names[node.name].append(node)
        for expression in (node.decorator_list + node.args.defaults
                           + [x for x in node.args.kw_defaults if x is not None]
                           + [x.annotation for x in (*node.args.posonlyargs,
                                                      *node.args.args,
                                                      *node.args.kwonlyargs,
                                                      node.args.vararg, node.args.kwarg)
                              if x is not None and x.annotation is not None]
                           + ([node.returns] if node.returns is not None else [])):
            self.visit(expression)

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_ClassDef(self, node):
        self.names[node.name].append(node)
        for expression in node.decorator_list + node.bases + [x.value for x in node.keywords]:
            self.visit(expression)

    def visit_Lambda(self, node):
        for expression in node.args.defaults + [x for x in node.args.kw_defaults if x is not None]:
            self.visit(expression)

    def visit_Global(self, node):
        self.blocked.update(node.names)

    visit_Nonlocal = visit_Global

    def visit_ExceptHandler(self, node):
        if node.name:
            self.names[node.name].append(node)
        self.generic_visit(node)

    def visit_MatchAs(self, node):
        if node.name:
            self.names[node.name].append(node)
        self.generic_visit(node)

    visit_MatchStar = visit_MatchAs

    def visit_MatchMapping(self, node):
        if node.rest:
            self.names[node.rest].append(node)
        self.generic_visit(node)

    def visit_Call(self, node):
        if isinstance(node.func, ast.Name) and node.func.id == 'exec':
            self.dynamic = True
        self.generic_visit(node)


class Calls(ast.NodeVisitor):
    def __init__(self, body):
        self.items = []
        for node in body:
            self.visit(node)

    def visit_Call(self, node):
        self.items.append(node)
        self.generic_visit(node)

    def visit_FunctionDef(self, node):
        return

    visit_AsyncFunctionDef = visit_FunctionDef
    visit_ClassDef = visit_FunctionDef
    visit_Lambda = visit_FunctionDef
    visit_ListComp = visit_FunctionDef
    visit_SetComp = visit_FunctionDef
    visit_DictComp = visit_FunctionDef
    visit_GeneratorExp = visit_FunctionDef


def _target(path, node, files, package_roots):
    if not node.module:
        return None
    parts = node.module.split('.')
    if node.level:
        root = path.split('/')[:-1]
        if node.level > len(root):
            return None
        root = root[:len(root) - node.level + 1]
        parts = root + parts
    else:
        prefix = package_roots.get(parts[0])
        if prefix is None or prefix + '/__init__.py' not in files:
            return None
        parts = prefix.split('/') + parts[1:]
    stem = '/'.join(parts)
    choices = [x for x in (stem+'.py', stem+'/__init__.py') if x in files and x != path]
    return choices[0] if len(choices) == 1 else None


def _lines(node):
    return node.end_lineno - min([node.lineno] + [d.lineno for d in node.decorator_list]) + 1


def _functions(tree):
    for node in tree.body:
        if isinstance(node, FUNCTIONS):
            yield node.name, node
        elif isinstance(node, ast.ClassDef):
            for method in node.body:
                if isinstance(method, FUNCTIONS):
                    yield node.name+'.'+method.name, method


def _wrapper_implementation(path, wrapper, modules, definitions):
    """One extra declaration, not recursive dependency or call-graph discovery."""
    if _lines(wrapper) > 12 or wrapper.decorator_list:
        return None
    local, module = Bindings(wrapper.body, wrapper.args), modules[path]
    if local.dynamic:
        return None
    names = {call.func.id for call in Calls(wrapper.body).items
             if isinstance(call.func, ast.Name) and call.func.id.startswith('_')}
    if len(names) != 1:
        return None
    name = next(iter(names))
    target = definitions[path].get(name)
    if (target is None or target is wrapper or target.decorator_list or name in local.names
            or name in local.blocked or name in module.blocked
            or module.names.get(name) != [target]):
        return None
    return {'path': path, 'wrapper': wrapper.name, 'definition': name,
            'wrapper_line': wrapper.lineno, 'implementation_line': target.lineno,
            'max_lines': max(20, _lines(target)+2)}


def discover(sources, snapshot_blobs, *, source_prefixes, test_prefixes,
             package_roots, max_cases=128):
    """Return draft cases plus trace/unknown counts for this bounded source set.

    ``package_roots`` is an explicit source-layout declaration, not inferred
    sys.path behavior. Missing cache files, imports, declarations or supported
    runtime callers remain unknown. No fetching, import execution or enqueueing.
    """
    if (type(max_cases) is not int or not 1 <= max_cases <= 128
            or not isinstance(sources, dict) or len(sources) > MAX_FILES
            or not isinstance(snapshot_blobs, dict)
            or not isinstance(source_prefixes, (list, tuple)) or not source_prefixes
            or not isinstance(test_prefixes, (list, tuple)) or not test_prefixes
            or not isinstance(package_roots, dict)):
        raise ValueError('expected a bounded explicit source catalog')
    for prefix in (*source_prefixes, *test_prefixes):
        if not isinstance(prefix, str) or not prefix.endswith('/') or not _safe_path(prefix+'anchor.py'):
            raise ValueError('unsafe catalog prefix')
    for name, root in package_roots.items():
        if (not isinstance(name, str) or not re.fullmatch(r'[A-Za-z_]\w*', name)
                or not isinstance(root, str) or not _safe_path(root+'/__init__.py')):
            raise ValueError('unsafe explicit package root')
    parsed, modules, definitions = {}, {}, {}
    counts = Counter()
    total = 0
    for path, raw in sorted(sources.items()):
        if not _safe_path(path) or not isinstance(raw, str):
            raise ValueError('unsafe source catalog entry')
        blob = snapshot_blobs.get(path)
        data = raw.encode('utf-8')
        if (not isinstance(blob, str) or not re.fullmatch('[0-9a-f]{40}', blob)
                or hashlib.sha1(b'blob '+str(len(data)).encode()+b'\0'+data).hexdigest() != blob):
            raise ValueError('source does not match its immutable Git blob: '+path)
        if len(data) > MAX_FILE_BYTES or total + len(data) > MAX_SOURCE_BYTES:
            counts['source_byte_bound'] += 1
            continue
        total += len(data)
        try:
            tree = ast.parse(raw)
        except (SyntaxError, ValueError, RecursionError):
            counts['parse_unavailable'] += 1
            continue
        bindings = Bindings(tree.body)
        if bindings.dynamic:
            counts['module_dynamic_or_star_import'] += 1
            continue
        parsed[path] = tree
        modules[path] = bindings
        names = defaultdict(list)
        for name, node in _functions(tree):
            names[name].append(node)
        definitions[path] = {name: items[0] for name, items in names.items()
                             if len(items) == 1 and _lines(items[0]) <= MAX_FUNCTION_LINES}
    edges = {}
    for path, table in definitions.items():
        module = modules[path]
        module_imports = {id(n) for n in parsed[path].body if isinstance(n, ast.ImportFrom)}
        for name, node in table.items():
            # Rebound class or top-level function declarations are ambiguous.
            root_name = name.split('.')[0]
            if len(module.names[root_name]) != 1:
                counts['declaration_rebound'] += 1
                continue
            local = Bindings(node.body, node.args)
            if local.dynamic:
                counts['function_dynamic_import_or_exec'] += 1
                continue
            local_imports = {id(n) for n in node.body if isinstance(n, ast.ImportFrom)}
            for call in Calls(node.body).items:
                if not isinstance(call.func, ast.Name):
                    continue
                alias = call.func.id
                if alias in local.blocked or alias in module.blocked:
                    continue
                writes = local.names.get(alias, [])
                scope = 'function' if writes else 'module'
                writes = writes or module.names.get(alias, [])
                if len(writes) != 1 or not isinstance(writes[0], ast.ImportFrom):
                    continue
                imp = writes[0]
                allowed = local_imports if scope == 'function' else module_imports
                if id(imp) not in allowed or (scope == 'function' and imp.end_lineno >= call.lineno):
                    counts['conditional_or_late_import'] += 1
                    continue
                destination = _target(path, imp, snapshot_blobs, package_roots)
                imported = next((a.name for a in imp.names if (a.asname or a.name) == alias), None)
                target = definitions.get(destination, {}).get(imported)
                if target is None or '.' in imported:
                    counts['target_body_unavailable'] += 1
                    continue
                target_writes = modules[destination].names.get(imported, [])
                if len(target_writes) != 1 or target_writes[0] is not target:
                    counts['target_rebound'] += 1
                    continue
                key = (path, name, destination, imported)
                edge = edges.setdefault(key, {
                    'caller_path': path, 'caller': name, 'target_path': destination,
                    'target': imported, 'import_line': imp.lineno,
                    'import_end_line': imp.end_lineno, 'binding_scope': scope,
                    'call_lines': [], 'caller_lines': _lines(node),
                    'target_lines': _lines(target)})
                edge['call_lines'].append(call.lineno)
    tests = defaultdict(list)
    production = []
    for edge in edges.values():
        if (any(edge['caller_path'].startswith(p) for p in test_prefixes)
                and edge['caller'].split('.')[-1].startswith('test_')):
            tests[(edge['target_path'], edge['target'])].append(edge)
        elif any(edge['caller_path'].startswith(p) for p in source_prefixes):
            production.append(edge)
    groups = {}
    for edge in production:
        caller_key = (edge['caller_path'], edge['caller'])
        helper_key = (edge['target_path'], edge['target'])
        relation = 'calls_production' if tests[caller_key] else 'calls_helper_only'
        choices = tests[caller_key] or tests[helper_key]
        if not choices:
            counts['no_direct_test_in_source_set'] += 1
            continue
        test = min(choices, key=lambda e: (e['caller_lines'], e['caller_path'], e['caller']))
        key = (*caller_key, test['caller_path'], test['caller'])
        group = groups.setdefault(key, {'edges': [], 'test': test, 'relation': relation})
        group['edges'].append(edge)
    drafts = []
    for key, group in sorted(groups.items()):
        # One caller/test question, rather than a separate task for every tiny
        # helper invoked by that same caller. Excess helpers remain explicit.
        ordered = sorted(group['edges'], key=lambda e: (e['target_lines'], e['target_path'], e['target']))
        chosen = ordered[:4]
        counts['helper_selections_omitted_by_case_bound'] += len(ordered)-len(chosen)
        edge, test, relation = chosen[0], group['test'], group['relation']
        caller_key = (edge['caller_path'], edge['caller'])
        identity = [*key, [(e['target_path'], e['target']) for e in chosen]]
        selections = [
            {'role': 'caller', 'path': caller_key[0], 'definition': caller_key[1], 'max_lines': max(20, edge['caller_lines']+2)}]
        selections += [
            {'role': 'consumer', 'path': e['target_path'], 'definition': e['target'], 'max_lines': max(20, e['target_lines']+2)}
            for e in chosen]
        implementations = []
        selected = {(s['path'], s['definition']) for s in selections}
        for e in chosen:
            path = e['target_path']
            extra = _wrapper_implementation(path, definitions[path][e['target']], modules, definitions)
            if extra is None or (path, extra['definition']) in selected:
                continue
            if len(selections) >= 5:  # Preserve the test and the six-selection bound.
                counts['wrapper_implementations_omitted_by_case_bound'] += 1
                continue
            implementations.append(extra)
            selected.add((path, extra['definition']))
            selections.append({k: extra[k] for k in ('path', 'definition', 'max_lines')} | {'role': 'consumer'})
        if implementations:
            identity.append([(e['path'], e['definition']) for e in implementations])
        selections += [
            {'role': 'test', 'path': test['caller_path'], 'definition': test['caller'], 'max_lines': max(20, test['caller_lines']+2)}]
        question = ('Trace this source-observed imported-function interaction. '
                    f'The selected test relation is {relation}; helper tests do not prove caller coverage. '
                    'First establish a real supported model/backend caller and actual binding. '
                    'Do not infer a defect or untested behavior from a static edge. '
                    'Preserve intended rejection and existing fixes; consult current related work. '
                    'Request one decisive missing observation or abstain. No code/test has been executed.')
        drafts.append({'case': {'id': 'import-chain-'+hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:20],
                                'question': question, 'sources': selections},
                       'production': chosen, 'omitted_helper_count': len(ordered)-len(chosen),
                       'test': test, 'test_relation': relation,
                       'wrapper_implementations': implementations})
    drafts.sort(key=lambda x: (x['test_relation'] != 'calls_production',
                              sum(s['max_lines'] for s in x['case']['sources']), x['case']['id']))
    return {'drafts': drafts[:max_cases], 'draft_count_before_limit': len(drafts),
            'source_files_supplied': len(sources), 'source_files_parsed': len(parsed),
            'source_bytes_examined': total, 'unique_import_edges': len(edges),
            'package_root_metadata': {
                root+'/__init__.py': root+'/__init__.py' in snapshot_blobs
                for root in package_roots.values()},
            'unknown_or_excluded_counts': dict(counts), 'model_calls': 0,
            'scope': 'LEXICAL_DRAFTS_NOT_RUNTIME_BINDING_COVERAGE_OR_DEFECT_PROOF'}
