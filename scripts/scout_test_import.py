"""Static direct-import selection for an explicitly named Python test."""
import ast
import re
import symtable


def named_test_definition_query(hints):
    """Require one explicitly named test and one bare definition request."""
    if not isinstance(hints, str):
        return None
    tests = set(re.findall(r"(?<![\w.])(test_[A-Za-z0-9_]+)(?![\w.])", hints[:2000]))
    definitions = re.findall(r"(?<![\w.])definition\(\s*([A-Za-z_]\w*)\s*\)", hints[:2000])
    return (next(iter(tests)), definitions[0]) if len(tests) == len(definitions) == 1 else None


def imported_test_definition_choice(source, files, *, test, symbol):
    """Locate a literal imported name in a preverified test and pinned path catalog.

    Scope checks reject ordinary Python shadowing. This does not follow
    re-exports, resolve dynamic bindings, import modules or acquire files.
    """
    if not all(isinstance(name, str) and re.fullmatch(r'[A-Za-z_]\w{0,127}', name)
               for name in (test, symbol)):
        raise ValueError('expected a test name and a bare symbol')
    if not isinstance(source, str) or len(source) > 512 * 1024:
        return dict(status='UNAVAILABLE', error_kind='INVALID_TEST_SOURCE')
    try:
        raw = source.encode('utf-8')
        if len(raw) > 512 * 1024:
            return dict(status='UNAVAILABLE', error_kind='TEST_SOURCE_BYTE_LIMIT')
        tree = ast.parse(source)
        module = symtable.symtable(source, '<pinned test>', 'exec')
    except (SyntaxError, ValueError, RecursionError):
        return dict(status='UNAVAILABLE', error_kind='TEST_BINDING_UNAVAILABLE')
    result = dict(status='ABSTAIN', logical_source_bytes=len(raw))
    matches = [
        (node, alias)
        for node in ast.walk(tree)
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for alias in node.names
        if alias.name == '*' or (alias.asname or alias.name.split('.')[0]) == symbol
    ]
    if len(matches) != 1:
        return dict(result, error_kind='IMPORT_BINDING_NOT_UNIQUE')
    node, alias = matches[0]
    if (not isinstance(node, ast.ImportFrom) or node.level
            or not node.module or alias.name == '*'):
        return dict(result, error_kind='DIRECT_ABSOLUTE_IMPORT_REQUIRED')

    functions = [function for function in tree.body
                 if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef))
                 and function.name == test]
    scopes = [scope for scope in module.get_children()
              if scope.get_type() == 'function' and scope.get_name() == test]
    if (len(functions) != 1 or len(scopes) != 1
            or symbol not in scopes[0].get_identifiers()):
        return dict(result, error_kind='TEST_SCOPE_NOT_UNIQUE_OR_REFERENCED')
    use = scopes[0].lookup(symbol)
    if not use.is_referenced() or use.is_assigned():
        return dict(result, error_kind='TEST_SHADOWS_IMPORTED_NAME')
    if node in tree.body:
        bound = module.lookup(symbol)
        if (not use.is_global() or not bound.is_imported()
                or bound.is_assigned() or bound.is_namespace()):
            return dict(result, error_kind='MODULE_BINDING_AMBIGUOUS')
    elif node not in functions[0].body or not use.is_local() or not use.is_imported():
        return dict(result, error_kind='DIRECT_ABSOLUTE_IMPORT_REQUIRED')
    elif any(isinstance(use_node, ast.Name) and use_node.id == symbol
             and isinstance(use_node.ctx, ast.Load) and use_node.lineno <= node.end_lineno
             for use_node in ast.walk(functions[0])):
        return dict(result, error_kind='IMPORT_AFTER_TEST_REFERENCE')

    stem = node.module.replace('.', '/')
    paths = [path for path in (stem + '.py', stem + '/__init__.py') if path in files]
    if len(paths) != 1:
        return dict(result, error_kind='IMPORTED_MODULE_PATH_NOT_UNIQUE')
    return dict(result, status='SELECTED', path=paths[0], symbol=alias.name,
                import_start=node.lineno, import_end=node.end_lineno)
