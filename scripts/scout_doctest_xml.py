"""doctest 2.4.12 native XML accounting; JUnit's tests counts assertions.

Count top-level TestCase outcomes separately from reported assertions. Ordinary
assertions, subcases, explicit skips and terminal test-case exceptions are
supported. Crashes, assertion exceptions, messages, expected-failure decorators
and changed runner semantics remain unqualified.
Saved reports do not prove execution, test quality or full-suite coverage.
"""
import json
import re
from xml.etree import ElementTree as ET


def case_id(filename, line, name):
    """Keep repeated names distinct by their actual reported source location."""
    if (not isinstance(filename, str) or not filename or type(line) is not int
            or not 1 <= line <= 999999999 or not isinstance(name, str)
            or not name or name != name.strip()):
        raise ValueError('invalid doctest case identity')
    value = json.dumps([filename, line, name], ensure_ascii=True, separators=(',', ':'))
    if len(value) > 512:
        raise ValueError('overlong doctest case identity')
    return value


def summarize(text, exit_code, expected_results, issue):
    counts = {'passed': 0, 'failed': 0, 'skipped': 0, 'errors': 0}
    metadata = {'producer_scope': 'doctest 2.4.12 native XML', 'accounting_complete': False,
                'reported_assertions': None, 'reported_test_cases': None}
    outcomes = {}

    def require(condition, message):
        if not condition:
            raise ValueError(message)

    def attrs(node, allowed, required=()):
        require(set(node.attrib) <= set(allowed) and set(required) <= set(node.attrib),
                'unsupported doctest XML attributes')

    def single(node, tag):
        children = node.findall(tag)
        require(len(children) == 1, 'missing or duplicate doctest XML terminal')
        return children[0]

    def counter(node, fields):
        values = {}
        for name in fields:
            raw = node.get(name, '')
            require(re.fullmatch(r'[0-9]{1,9}', raw) is not None,
                    'invalid doctest XML counter')
            values[name] = int(raw)
        require(not list(node), 'nested doctest XML counter content')
        return values

    def location(node):
        require(bool(node.get('filename')) and re.fullmatch(
            r'[1-9][0-9]{0,8}', node.get('line', '')) is not None,
            'missing doctest XML source location')

    def expressions(node, depth=0):
        require(depth <= 32, 'doctest XML subcase nesting exceeds 32 levels')
        passed = failed = exceptions = 0
        for child in node:
            if child.tag == 'OverallResultsAsserts':
                require(node.tag == 'TestCase', 'unexpected doctest XML subcase terminal')
            elif child.tag == 'SubCase':
                attrs(child, ('name', 'filename', 'line'), ('name', 'filename', 'line'))
                location(child)
                p, f, e = expressions(child, depth + 1)
                passed += p
                failed += f
                exceptions += e
            elif child.tag == 'Exception':
                attrs(child, ('crash',), ('crash',))
                require(child.get('crash') == 'false' and not list(child),
                        'unsupported doctest crash or exception content')
                exceptions += 1
            elif child.tag == 'Expression':
                attrs(child, ('success', 'type', 'filename', 'line'),
                      ('success', 'type', 'filename', 'line'))
                location(child)
                require(child.get('success') in {'true', 'false'}
                        and child.get('type') in {'CHECK', 'REQUIRE'},
                        'unsupported doctest assertion semantics')
                require(all(c.tag in {'Original', 'Expanded'} and not list(c)
                            and not c.attrib for c in child),
                        'unsupported doctest expression content')
                require(len(child.findall('Original')) == 1
                        and len(child.findall('Expanded')) == 1,
                        'missing or duplicate doctest expression text')
                passed += child.get('success') == 'true'
                failed += child.get('success') == 'false'
            else:
                raise ValueError('unsupported doctest outcome content')
        return passed, failed, exceptions

    try:
        require(not re.search(r'<!\s*(?:DOCTYPE|ENTITY)\b', text, re.IGNORECASE),
                'doctest DTD/entity declarations are unsupported')
        root = ET.fromstring(text)
        require(root.tag == 'doctest' and root.get('version') == '2.4.12',
                'unsupported doctest XML producer/version; use native XML, not JUnit')
        attrs(root, ('binary', 'version'), ('binary', 'version'))
        require(bool(root.get('binary')), 'missing doctest binary identity')
        require(all(c.tag in {'Options', 'TestSuite', 'OverallResultsAsserts',
                              'OverallResultsTestCases'} for c in root),
                'unsupported doctest XML root content')
        options = single(root, 'Options')
        attrs(options, ('order_by', 'rand_seed', 'first', 'last', 'abort_after',
                        'subcase_filter_levels', 'case_sensitive', 'no_throw', 'no_skip'))
        require(not list(options) and all(options.get(k) == value for k, value in {
            'first': '0', 'last': '4294967295', 'abort_after': '0',
            'subcase_filter_levels': '2147483647', 'no_throw': 'false',
            'no_skip': 'false'}.items()), 'unsupported doctest runner options')
        assertions = single(root, 'OverallResultsAsserts')
        cases = single(root, 'OverallResultsTestCases')
        attrs(assertions, ('successes', 'failures'), ('successes', 'failures'))
        attrs(cases, ('successes', 'failures', 'skipped'), ('successes', 'failures', 'skipped'))
        ac = counter(assertions, ('successes', 'failures'))
        cc = counter(cases, ('successes', 'failures', 'skipped'))
        metadata.update(reported_assertions=ac, reported_test_cases=cc)
        require(list(root)[-2:] == [assertions, cases], 'doctest terminals are not last')
        suites = root.findall('TestSuite')
        require(bool(suites), 'missing doctest test suite')
        ap = af = 0
        for suite in suites:
            attrs(suite, ('name',))
            require(all(c.tag == 'TestCase' for c in suite), 'unsupported doctest suite content')
            for case in suite:
                attrs(case, ('name', 'filename', 'line', 'skipped'),
                      ('name', 'filename', 'line'))
                location(case)
                name = case_id(case.get('filename'), int(case.get('line')), case.get('name'))
                require(name not in outcomes, 'duplicate doctest case identity')
                if 'skipped' in case.attrib:
                    require(case.get('skipped') == 'true' and not list(case),
                            'unsupported doctest skipped case content')
                    outcome = 'skipped'
                else:
                    terminal = single(case, 'OverallResultsAsserts')
                    require(list(case)[-1] is terminal, 'doctest case terminal is not last')
                    attrs(terminal, ('successes', 'failures', 'test_case_success'),
                          ('successes', 'failures', 'test_case_success'))
                    values = counter(terminal, ('successes', 'failures'))
                    p, f, exceptions = expressions(case)
                    if exceptions:
                        require(len(case.findall('Exception')) == 1,
                                'doctest exception lacks a single case-level terminal')
                    require(f == values['failures'] and p in {0, values['successes']},
                            'doctest expression/assertion cardinality mismatch')
                    require(terminal.get('test_case_success') in {'true', 'false'} and
                            (terminal.get('test_case_success') == 'true') == (f == exceptions == 0),
                            'doctest case/assertion outcome mismatch')
                    ap += values['successes']
                    af += values['failures']
                    outcome = 'errors' if exceptions else 'failed' if f else 'passed'
                outcomes[name] = outcome
        require((ap, af) == (ac['successes'], ac['failures']),
                'doctest assertion/terminal cardinality mismatch')
        observed = {key: sum(v == key for v in outcomes.values()) for key in counts}
        failed_cases = observed['failed'] + observed['errors']
        require((observed['passed'], failed_cases, observed['skipped']) ==
                (cc['successes'], cc['failures'], cc['skipped']),
                'doctest case/terminal cardinality mismatch')
        require(type(exit_code) is int and exit_code == int(bool(failed_cases)),
                'doctest exit/case outcome mismatch')
        counts.update(observed)
        for name, outcome in outcomes.items():
            if name in expected_results and outcome != 'errors':
                expected_results[name][outcome] += 1
        metadata['accounting_complete'] = True
        if observed['errors']:
            issue('doctest test-case exceptions are not assertion-failure reproductions')
        return counts, {n for n, v in outcomes.items() if v in {'passed', 'failed'}}, len(suites), (
            'fail' if failed_cases else 'pass'), metadata
    except (ValueError, ET.ParseError, RecursionError) as exc:
        issue(str(exc) if isinstance(exc, ValueError) else 'malformed or truncated doctest XML')
        return counts, set(), 0, None, metadata
