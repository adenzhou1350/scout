"""Offline adversarial source fixtures; no target import or provider calls."""

import ast
import hashlib
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from scout_contract_cases import validate_cases
from scout_import_contract_catalog import discover


def blob(text):
    data = text.encode()
    return hashlib.sha1(b'blob '+str(len(data)).encode()+b'\0'+data).hexdigest()


class ImportContractCatalogTests(unittest.TestCase):
    def setUp(self):
        self.sources = {
            'pkg/__init__.py': '',
            'pkg/domain/__init__.py': '',
            'pkg/domain/helper.py': 'def convert(x):\n    return x + 1\n',
            'pkg/domain/layer.py': 'from .helper import convert as quantize\n'
                                   'def apply(x):\n    return quantize(x)\n',
            'tests/test_layer.py': 'from pkg.domain.layer import apply\n'
                                   'def test_result():\n    assert apply(1) == 2\n',
        }

    def run_catalog(self, **kwargs):
        return discover(self.sources, {p: blob(t) for p,t in self.sources.items()},
                        source_prefixes=['pkg/domain/'], test_prefixes=['tests/'],
                        package_roots={'pkg':'pkg'}, **kwargs)

    def test_alias_relative_import_and_direct_production_test_form_three_sources(self):
        result = self.run_catalog()
        self.assertEqual(len(result['drafts']), 1)
        draft = result['drafts'][0]
        self.assertEqual(draft['test_relation'], 'calls_production')
        self.assertEqual(draft['production'][0]['target'], 'convert')
        self.assertEqual(draft['production'][0]['call_lines'], [3])
        self.assertEqual(draft['production'][0]['import_line'], 1)
        spec = {'source_prefixes':['pkg/domain/'], 'contract_cases':[draft['case']]}
        validate_cases(spec)
        self.assertEqual(result['model_calls'], 0)

    def test_helper_only_test_is_explicitly_weaker(self):
        self.sources['tests/test_layer.py'] = ('from pkg.domain.helper import convert\n'
                                             'def test_helper():\n    assert convert(1) == 2\n')
        draft = self.run_catalog()['drafts'][0]
        self.assertEqual(draft['test_relation'], 'calls_helper_only')
        self.assertIn('do not prove caller coverage', draft['case']['question'])

    def test_package_marker_metadata_is_distinct_from_supplied_source_bodies(self):
        sources = {p: text for p, text in self.sources.items() if p != 'pkg/__init__.py'}
        blobs = {p: blob(text) for p, text in self.sources.items()}
        options = {'source_prefixes': ['pkg/domain/'], 'test_prefixes': ['tests/'],
                   'package_roots': {'pkg': 'pkg'}}
        complete = discover(sources, blobs, **options)
        del blobs['pkg/__init__.py']
        incomplete = discover(sources, blobs, **options)
        self.assertEqual(len(complete['drafts']), 1)
        self.assertEqual(incomplete['drafts'], [])
        self.assertEqual(complete['package_root_metadata'], {'pkg/__init__.py': True})
        self.assertEqual(incomplete['package_root_metadata'], {'pkg/__init__.py': False})
        self.assertEqual(complete['model_calls'], incomplete['model_calls'])

    def test_parameter_shadowing_does_not_match_module_import(self):
        self.sources['pkg/domain/layer.py'] = ('from .helper import convert as quantize\n'
                                              'def apply(x, quantize):\n    return quantize(x)\n')
        self.assertEqual(self.run_catalog()['drafts'], [])

    def test_assignment_anywhere_in_function_shadows_global_import(self):
        for tail in ['    quantize = other\n', '    del quantize\n',
                     '    for quantize in items:\n        pass\n',
                     '    with ctx() as quantize:\n        pass\n',
                     '    try:\n        pass\n    except Exception as quantize:\n        pass\n',
                     '    match x:\n        case {"f": quantize}:\n            pass\n']:
            with self.subTest(tail=tail):
                self.sources['pkg/domain/layer.py'] = ('from .helper import convert as quantize\n'
                    'def apply(x):\n    result = quantize(x)\n'+tail+'    return result\n')
                self.assertEqual(self.run_catalog()['drafts'], [])

    def test_local_unconditional_import_before_call_is_accepted(self):
        self.sources['pkg/domain/layer.py'] = ('def apply(x):\n'
            '    from .helper import convert as quantize\n    return quantize(x)\n')
        self.assertEqual(self.run_catalog()['drafts'][0]['production'][0]['binding_scope'], 'function')

    def test_conditional_or_late_local_import_does_not_prove_binding(self):
        for body in [
            '    if x:\n        from .helper import convert as quantize\n    return quantize(x)\n',
            '    result = quantize(x)\n    from .helper import convert as quantize\n    return result\n',
            '    try:\n        from .helper import convert as quantize\n    except ImportError:\n        pass\n    return quantize(x)\n',
        ]:
            with self.subTest(body=body):
                self.sources['pkg/domain/layer.py'] = 'def apply(x):\n'+body
                self.assertEqual(self.run_catalog()['drafts'], [])

    def test_nested_imports_and_comprehension_calls_are_not_outer_edges(self):
        self.sources['pkg/domain/layer.py'] = ('def apply(x):\n'
            '    def nested():\n        from .helper import convert as quantize\n'
            '        return quantize(x)\n    return quantize(x)\n')
        self.assertEqual(self.run_catalog()['drafts'], [])
        self.sources['pkg/domain/layer.py'] = ('from .helper import convert as quantize\n'
            'def apply(x):\n    return [quantize(x) for x in items]\n')
        self.assertEqual(self.run_catalog()['drafts'], [])

    def test_default_expression_rebinding_in_nested_declaration_is_observed(self):
        for statement in [
            '    def nested(x=(quantize := other)):\n        pass\n',
            '    class Nested(metaclass=(quantize := other)):\n        pass\n',
            '    make = lambda x=(quantize := other): x\n',
        ]:
            with self.subTest(statement=statement):
                self.sources['pkg/domain/layer.py'] = ('from .helper import convert as quantize\n'
                    'def apply(x):\n'+statement+'    return quantize(x)\n')
                self.assertEqual(self.run_catalog()['drafts'], [])

    def test_module_rebinding_and_star_or_exec_abstain(self):
        for extra in ['quantize = other\n', 'from other import *\n', 'exec(code)\n']:
            with self.subTest(extra=extra):
                self.sources['pkg/domain/layer.py'] = ('from .helper import convert as quantize\n'
                    +extra+'def apply(x):\n    return quantize(x)\n')
                self.assertEqual(self.run_catalog()['drafts'], [])

    def test_target_rebinding_and_overloads_are_not_accepted(self):
        for extra in ['convert = wrapper(convert)\n', 'def convert(x):\n    return x\n']:
            with self.subTest(extra=extra):
                self.sources['pkg/domain/helper.py'] = 'def convert(x):\n    return x + 1\n'+extra
                self.assertEqual(self.run_catalog()['drafts'], [])

    def test_variadic_annotation_rebinding_does_not_leave_a_false_global_edge(self):
        for signature in ['*args: (quantize := other)', '**kwargs: (quantize := other)']:
            with self.subTest(signature=signature):
                source = ('from .helper import convert as quantize\n'
                    f'def annotate({signature}):\n    pass\n'
                    'def apply(x):\n    return quantize(x)\n')
                ast.parse(source, feature_version=(3, 10))
                self.sources['pkg/domain/layer.py'] = source
                self.assertEqual(self.run_catalog()['drafts'], [])

    def test_ambiguous_module_package_target_is_not_guessed(self):
        self.sources['pkg/domain/helper/__init__.py'] = 'def convert(x):\n    return x\n'
        self.assertEqual(self.run_catalog()['drafts'], [])

    def test_missing_test_or_missing_cached_target_remains_unknown(self):
        self.sources.pop('tests/test_layer.py')
        result = self.run_catalog()
        self.assertEqual(result['drafts'], [])
        self.assertEqual(result['unknown_or_excluded_counts']['no_direct_test_in_source_set'], 1)
        self.sources.pop('pkg/domain/helper.py')
        self.assertEqual(self.run_catalog()['drafts'], [])

    def test_source_identity_mismatch_unsafe_path_and_undeclared_layout_fail(self):
        blobs = {p:blob(t) for p,t in self.sources.items()}
        blobs['pkg/domain/helper.py'] = '0'*40
        with self.assertRaises(ValueError):
            discover(self.sources, blobs, source_prefixes=['pkg/domain/'],
                     test_prefixes=['tests/'], package_roots={'pkg':'pkg'})
        self.sources['../outside.py'] = 'pass\n'
        with self.assertRaises(ValueError):
            self.run_catalog()
        self.sources.pop('../outside.py')
        result = discover(self.sources, {p:blob(t) for p,t in self.sources.items()},
                          source_prefixes=['pkg/domain/'], test_prefixes=['tests/'], package_roots={})
        self.assertEqual(result['drafts'], [])

    def test_same_call_pair_is_collapsed_and_id_survives_unrelated_source_changes(self):
        self.sources['pkg/domain/layer.py'] = ('from .helper import convert as quantize\n'
            'def apply(x):\n    return quantize(x) + quantize(x)\n')
        first = self.run_catalog()['drafts']
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0]['production'][0]['call_lines'], [3,3])
        self.sources['pkg/domain/helper.py'] += '\nUNRELATED = 1\n'
        self.assertEqual(first[0]['case']['id'], self.run_catalog()['drafts'][0]['case']['id'])

    def test_overlong_function_and_parse_failure_have_no_silent_fallback(self):
        self.sources['pkg/domain/helper.py'] = 'def convert(x):\n'+('    x += 1\n'*159)+'    return x\n'
        self.assertEqual(self.run_catalog()['drafts'], [])
        self.sources['pkg/domain/helper.py'] = 'def not valid(:\n'
        result = self.run_catalog()
        self.assertEqual(result['drafts'], [])
        self.assertEqual(result['unknown_or_excluded_counts']['parse_unavailable'], 1)

    def test_multiple_helpers_of_same_tested_caller_are_one_bounded_question(self):
        names = ['convert']+[f'helper_{i}' for i in range(5)]
        self.sources['pkg/domain/helper.py'] = ''.join(f'def {n}(x):\n    return x\n' for n in names)
        self.sources['pkg/domain/layer.py'] = ('from .helper import '+', '.join(names)+'\n'
            'def apply(x):\n    return '+' + '.join(f'{n}(x)' for n in names)+'\n')
        result = self.run_catalog()
        self.assertEqual(len(result['drafts']), 1)
        draft = result['drafts'][0]
        self.assertEqual(len(draft['case']['sources']), 6)
        self.assertEqual(len(draft['production']), 4)
        self.assertEqual(draft['omitted_helper_count'], 2)
        validate_cases({'source_prefixes':['pkg/domain/'], 'contract_cases':[draft['case']]})

    def test_short_dispatch_wrapper_keeps_its_private_implementation(self):
        self.sources['pkg/domain/helper.py'] = (
            'def _convert_impl(x):\n    return x + 1\n'
            'def convert(x):\n'
            '    if compiling():\n        return ops.convert(x)\n'
            '    return _convert_impl(x)\n')
        draft = self.run_catalog()['drafts'][0]
        self.assertEqual([s['definition'] for s in draft['case']['sources']],
                         ['apply', 'convert', '_convert_impl', 'test_result'])
        self.assertEqual(len(draft['production']), 1)
        self.assertEqual(draft['wrapper_implementations'][0]['wrapper'], 'convert')
        self.assertEqual(draft['wrapper_implementations'][0]['implementation_line'], 1)
        validate_cases({'source_prefixes':['pkg/domain/'], 'contract_cases':[draft['case']]})

    def test_private_name_shadowing_and_rebinding_do_not_select_an_implementation(self):
        for signature, statement, suffix in [
            ('x, _convert_impl', '', ''),
            ('x, *_convert_impl', '', ''),
            ('x, **_convert_impl', '', ''),
            ('x', '    _convert_impl = other\n', ''),
            ('x', '    global _convert_impl\n', ''),
            ('x', '', '_convert_impl = other\n'),
            ('x', '', 'def _convert_impl(x):\n    return x\n'),
        ]:
            with self.subTest(signature=signature, statement=statement, suffix=suffix):
                self.sources['pkg/domain/helper.py'] = (
                    'def _convert_impl(x):\n    return x + 1\n'
                    f'def convert({signature}):\n'+statement+
                    '    return _convert_impl(x)\n'+suffix)
                draft = self.run_catalog()['drafts'][0]
                self.assertEqual(len(draft['case']['sources']), 3)
                self.assertEqual(draft.get('wrapper_implementations', []), [])

    def test_multiple_private_calls_decorators_and_nested_calls_are_not_expanded(self):
        for body, decorator in [
            ('    return _convert_impl(x) + _check(x)\n', ''),
            ('    return _convert_impl(x)\n', '@decorate\n'),
            ('    return lambda: _convert_impl(x)\n', ''),
            ('    return [_convert_impl(v) for v in x]\n', ''),
            ('    exec(code)\n    return _convert_impl(x)\n', ''),
        ]:
            with self.subTest(body=body, decorator=decorator):
                self.sources['pkg/domain/helper.py'] = (
                    'def _convert_impl(x):\n    return x + 1\n'
                    'def _check(x):\n    return x\n'+decorator+'def convert(x):\n'+body)
                draft = self.run_catalog()['drafts'][0]
                self.assertEqual(len(draft['case']['sources']), 3)
                self.assertEqual(draft.get('wrapper_implementations', []), [])

    def test_implementation_expansion_is_one_hop_and_keeps_other_case_ids_stable(self):
        original_id = self.run_catalog()['drafts'][0]['case']['id']
        self.sources['pkg/domain/helper.py'] = (
            'def _second(x):\n    return x + 1\n'
            'def _convert_impl(x):\n    return _second(x)\n'
            'def convert(x):\n    return _convert_impl(x)\n')
        draft = self.run_catalog()['drafts'][0]
        self.assertNotEqual(draft['case']['id'], original_id)
        self.assertEqual([s['definition'] for s in draft['case']['sources']],
                         ['apply', 'convert', '_convert_impl', 'test_result'])
        self.sources['pkg/domain/helper.py'] += '\nUNRELATED = 2\n'
        self.assertEqual(draft['case']['id'], self.run_catalog()['drafts'][0]['case']['id'])

    def test_full_case_does_not_displace_direct_helpers_or_test(self):
        names = ['convert', 'first', 'second', 'third']
        self.sources['pkg/domain/helper.py'] = (
            'def _convert_impl(x):\n    return x + 1\n'+
            ''.join(f'def {n}(x):\n    return _convert_impl(x)\n' for n in names))
        self.sources['pkg/domain/layer.py'] = ('from .helper import '+', '.join(names)+'\n'
            'def apply(x):\n    return '+' + '.join(f'{n}(x)' for n in names)+'\n')
        result = self.run_catalog()
        draft = result['drafts'][0]
        self.assertEqual(len(draft['case']['sources']), 6)
        self.assertEqual(draft['case']['sources'][-1]['role'], 'test')
        self.assertEqual(draft.get('wrapper_implementations', []), [])
        self.assertEqual(result['unknown_or_excluded_counts'].get('wrapper_implementations_omitted_by_case_bound', 0), 4)

    def test_long_dispatchers_or_unavailable_private_bodies_stay_bounded(self):
        for implementation, dispatcher in [
            ('def _convert_impl(x):\n    return x\n',
             'def convert(x):\n'+'    x += 1\n'*12+'    return _convert_impl(x)\n'),
            ('def _convert_impl(x):\n'+'    x += 1\n'*159+'    return x\n',
             'def convert(x):\n    return _convert_impl(x)\n'),
            ('@decorate\ndef _convert_impl(x):\n    return x\n',
             'def convert(x):\n    return _convert_impl(x)\n'),
        ]:
            with self.subTest(implementation=implementation[:40], dispatcher=dispatcher[:40]):
                self.sources['pkg/domain/helper.py'] = implementation+dispatcher
                draft = self.run_catalog()['drafts'][0]
                self.assertEqual(len(draft['case']['sources']), 3)
                self.assertEqual(draft.get('wrapper_implementations', []), [])


if __name__ == '__main__':
    unittest.main()
