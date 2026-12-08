"""Accounting tests from native doctest outputs, not target-code simulations."""
import copy
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import scout_doctest_xml as doctest
import scout_native_results as native
import scout_native_run as runner

FIXTURES = Path(__file__).parent / 'fixtures' / 'doctest24'


class DoctestXMLTests(unittest.TestCase):
    def setUp(self):
        self.passing = ET.fromstring((FIXTURES / 'fastfloat.xml').read_text())
        self.mixed = ET.fromstring((FIXTURES / 'mixed.xml').read_text())
        self.pass_id = doctest.case_id('basictest.cpp', 1156, 'double.general')
        self.fail_id = doctest.case_id('reporter_fixture.cpp', 9, 'two_assertions_fail')

    def summary(self, root, code=0, expected=None):
        text = root if isinstance(root, str) else ET.tostring(root, encoding='unicode')
        return native.summarize(text, format='doctest-xml', exit_code=code,
                                expected_tests=[self.pass_id] if expected is None else expected)

    def test_native_8045_assertions_are_24_cases(self):
        result = self.summary(self.passing)
        self.assertEqual((result['status'], result['passed'], result['executed']),
                         ('TESTS_PASSED', 24, 24))
        self.assertEqual(result['doctest_xml']['reported_assertions'],
                         {'successes': 8045, 'failures': 0})
        self.assertEqual(result['expected_test_results'][self.pass_id]['passed'], 1)

    def test_two_failing_assertions_are_one_failed_case_and_skip_is_not_executed(self):
        result = self.summary(self.mixed, 1, [self.fail_id])
        self.assertEqual((result['status'], result['passed'], result['failed'],
                          result['skipped'], result['executed']),
                         ('TESTS_FAILED', 1, 1, 1, 2))
        self.assertEqual(result['doctest_xml']['reported_assertions']['failures'], 2)

    def test_real_duplicate_names_remain_distinct_by_line(self):
        ids = [doctest.case_id('basictest.cpp', line, 'issue19') for line in (684, 718)]
        result = self.summary(self.passing, expected=ids)
        self.assertEqual(result['status'], 'TESTS_PASSED')
        self.assertTrue(all(result['expected_test_results'][name]['passed'] == 1 for name in ids))

    def test_duplicate_full_identity_is_not_double_counted(self):
        self.passing.find('TestSuite').append(copy.deepcopy(self.passing.find('.//TestCase')))
        self.assert_unknown(self.summary(self.passing))

    def assert_unknown(self, result):
        self.assertEqual(result['status'], 'INCONCLUSIVE')
        self.assertIsNone(result['executed'])
        self.assertIsNone(result['failed'])

    def test_case_and_assertion_totals_must_both_match(self):
        for path in ('OverallResultsAsserts', 'OverallResultsTestCases'):
            root = copy.deepcopy(self.passing)
            root.find(path).set('successes', '999')
            self.assert_unknown(self.summary(root))

    def test_failed_expression_must_match_its_case_terminal(self):
        self.mixed.find('.//Expression').set('success', 'true')
        self.assert_unknown(self.summary(self.mixed, 1, [self.fail_id]))

    def test_skip_cannot_hide_failure_or_satisfy_an_executed_target(self):
        skipped = self.mixed.find('.//TestCase[@skipped]')
        name = doctest.case_id('reporter_fixture.cpp', 14, 'explicitly_skipped')
        result = self.summary(self.mixed, 1, [name])
        self.assertEqual(result['status'], 'INCONCLUSIVE')
        self.assertIn(name, result['missing_expected_tests'])
        ET.SubElement(skipped, 'Expression')
        self.assert_unknown(self.summary(self.mixed, 1, [self.fail_id]))

    def test_exit_must_match_native_case_outcomes(self):
        self.assert_unknown(self.summary(self.mixed, 0, [self.fail_id]))
        self.assert_unknown(self.summary(self.passing, 1))

    def test_expected_failures_malformed_exceptions_and_messages_are_not_qualified(self):
        for tag in ('Exception', 'Message'):
            root = copy.deepcopy(self.passing)
            root.find('.//TestCase').insert(0, ET.Element(tag))
            self.assert_unknown(self.summary(root))
        self.passing.find('.//TestCase/OverallResultsAsserts').set('expected_failures', '1')
        self.assert_unknown(self.summary(self.passing))

    def test_native_exceptions_are_counted_separately_from_assertion_failures(self):
        text = (FIXTURES / 'exception.xml').read_text()
        assertion = doctest.case_id('exception_fixture.cpp', 18, 'assertion_failure')
        nested = doctest.case_id('exception_fixture.cpp', 12, 'subcase_exception')
        result = self.summary(text, 1, [assertion, nested])
        self.assertEqual(result['status'], 'INCONCLUSIVE')
        self.assertEqual((result['passed'], result['failed'], result['errors']), (1, 1, 2))
        self.assertEqual(result['doctest_xml']['reported_test_cases']['failures'], 3)
        self.assertEqual(result['expected_test_results'][assertion]['failed'], 1)
        self.assertEqual(result['expected_test_results'][nested]['failed'], 0)
        self.assertEqual(result['missing_expected_tests'], [nested])

    def test_crash_or_unclosed_subcase_exception_has_unknown_accounting(self):
        text = (FIXTURES / 'exception.xml').read_text()
        expected = [doctest.case_id('exception_fixture.cpp', 5, 'healthy')]
        root = ET.fromstring(text)
        nested = root.find('.//TestCase[@name="subcase_exception"]')
        nested.remove(nested.find('Exception'))
        self.assert_unknown(self.summary(root, 1, expected))
        root = ET.fromstring(text)
        root.find('.//Exception').set('crash', 'true')
        self.assert_unknown(self.summary(root, 1, expected))

    def test_successful_expression_inventory_is_optional_but_partial_is_rejected(self):
        root = ET.fromstring((FIXTURES / 'mixed.xml').read_text())
        case = root.find('.//TestCase')
        expression = copy.deepcopy(root.find('.//Expression'))
        expression.set('success', 'true')
        case.insert(0, expression)
        self.assert_unknown(self.summary(root, 1, [self.fail_id]))
        case.insert(0, copy.deepcopy(expression))
        self.assertEqual(self.summary(root, 1, [self.fail_id])['status'], 'TESTS_FAILED')

    def test_subcase_expressions_do_not_become_extra_cases(self):
        case = self.mixed.find('.//TestCase[@name="two_assertions_fail"]')
        subcase = ET.Element('SubCase', name='boundary', filename='reporter_fixture.cpp', line='10')
        for expression in case.findall('Expression'):
            case.remove(expression)
            subcase.append(expression)
        case.insert(0, subcase)
        self.assertEqual(self.summary(self.mixed, 1, [self.fail_id])['failed'], 1)

    def test_truncated_foreign_version_junit_and_dtd_are_unknown(self):
        self.assert_unknown(self.summary('<doctest'))
        self.assert_unknown(self.summary('<testsuites><testsuite tests="8045"/></testsuites>'))
        self.passing.set('version', '3.0.0')
        self.assert_unknown(self.summary(self.passing))
        self.assert_unknown(self.summary('<!DOCTYPE doctest [<!ENTITY a "value">]><doctest/>'))

    def test_missing_or_duplicate_terminals_and_changed_options_are_unknown(self):
        root = copy.deepcopy(self.passing)
        root.remove(root.find('OverallResultsAsserts'))
        self.assert_unknown(self.summary(root))
        self.passing.append(copy.deepcopy(self.passing.find('OverallResultsTestCases')))
        self.assert_unknown(self.summary(self.passing))
        root = copy.deepcopy(self.mixed)
        root.find('Options').set('abort_after', '1')
        self.assert_unknown(self.summary(root, 1, [self.fail_id]))

    def test_runner_rejects_report_path_aliases_before_execution(self):
        with tempfile.TemporaryDirectory() as temp:
            for option in ('--reporters=junit', '--out=old.xml', '-r=xml', '--dt-out=old.xml'):
                with (
                    patch.object(runner, 'source_identities', side_effect=AssertionError('must not run')),
                    self.assertRaisesRegex(ValueError, 'runner owns doctest'),
                ):
                    runner.run(cwd=temp, output=Path(temp) / 'out',
                               command=[sys.executable, option], sources={}, format='doctest-xml',
                               expected_tests=[self.pass_id], native_windows=sys.platform=='win32')


if __name__ == '__main__':
    unittest.main()
