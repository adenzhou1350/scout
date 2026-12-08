"""Storage/adapter controls; real pytest reporter qualification is separate."""

import gzip
import hashlib
import io
import json
import os
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import scout_junit_gzip as adapter
import scout_native_results as native
import scout_native_run as runner


def report(failed=False):
    failure = '<failure message="expected regression" />' if failed else ''
    return (
        f'<testsuite tests="2" failures="{int(failed)}" errors="0" skipped="0">'
        f'<testcase classname="tests.contract" name="test_regression">{failure}</testcase>'
        '<testcase classname="tests.contract" name="test_control" /></testsuite>'
    )


class GzipReportTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.path = self.root / "junit.xml.gz"

    def write(self, text):
        self.path.write_bytes(gzip.compress(text.encode(), mtime=0))
        return adapter.read_report(self.path, max_decoded_bytes=native.MAX_BYTES)

    def test_complete_stream_preserves_bytes_and_both_digests(self):
        text = report().replace('><', '>\r\n<')
        decoded, metadata = self.write(text)
        self.assertEqual(decoded, text)
        self.assertEqual(metadata['sha256'], hashlib.sha256(self.path.read_bytes()).hexdigest())
        self.assertEqual(metadata['decoded_sha256'], hashlib.sha256(text.encode()).hexdigest())
        self.assertEqual(metadata['decoded_bytes'], len(text.encode()))
        self.assertEqual(metadata['stored_bytes'], self.path.stat().st_size)

    def test_empty_or_invalid_gzip_never_becomes_a_report(self):
        for raw in (b'', b'plain XML', b'\x1f\x8b\x08'):
            with self.subTest(raw=raw):
                self.path.write_bytes(raw)
                with self.assertRaisesRegex(ValueError, 'invalid or incomplete'):
                    adapter.read_report(self.path, max_decoded_bytes=native.MAX_BYTES)

    def test_truncated_crc_and_trailing_garbage_reject(self):
        good = gzip.compress(report().encode(), mtime=0)
        bad_crc = good[:-8] + bytes((good[-8] ^ 1,)) + good[-7:]
        for raw in (good[:-1], good[:12], bad_crc, good + b'junk'):
            with self.subTest(length=len(raw)):
                self.path.write_bytes(raw)
                with self.assertRaisesRegex(ValueError, 'invalid or incomplete'):
                    adapter.read_report(self.path, max_decoded_bytes=native.MAX_BYTES)

    def test_decoded_budget_checked_before_unbounded_expansion(self):
        self.path.write_bytes(gzip.compress(b'x' * (native.MAX_BYTES + 1), mtime=0))
        with self.assertRaisesRegex(ValueError, 'decoded JUnit exceeds'):
            adapter.read_report(self.path, max_decoded_bytes=native.MAX_BYTES)

    def test_compressed_budget_is_independent_of_decoded_allowance(self):
        with patch.object(Path, 'is_symlink', return_value=False), \
                patch.object(Path, 'is_file', return_value=True), \
                patch.object(Path, 'open', return_value=io.BytesIO(b'x' * (adapter.MAX_COMPRESSED_BYTES + 1))), \
                self.assertRaisesRegex(ValueError, 'compressed JUnit exceeds'):
            adapter.read_report(self.path, max_decoded_bytes=native.MAX_PYTEST_REPORT_BYTES)

    def test_invalid_budget_rejects_before_file_read(self):
        for value in (True, 0, -1, '100', adapter.MAX_DECODED_BYTES + 1):
            with self.subTest(value=value), patch.object(Path, 'open') as opened:
                with self.assertRaises(ValueError):
                    adapter.read_report(self.path, max_decoded_bytes=value)
                opened.assert_not_called()

    def test_missing_file_does_not_fall_back_to_plain_xml(self):
        (self.root / 'junit.xml').write_text(report())
        with self.assertRaisesRegex(ValueError, 'missing or non-regular'):
            adapter.read_report(self.path, max_decoded_bytes=native.MAX_BYTES)

    @unittest.skipIf(os.name == 'nt', 'symlink creation may require Windows privileges')
    def test_symlink_report_is_rejected(self):
        real = self.root / 'real.gz'
        real.write_bytes(gzip.compress(report().encode()))
        self.path.symlink_to(real)
        with self.assertRaisesRegex(ValueError, 'missing or non-regular'):
            adapter.read_report(self.path, max_decoded_bytes=native.MAX_BYTES)

    def test_non_utf8_stream_is_not_lossily_decoded(self):
        self.path.write_bytes(gzip.compress(b'\xff', mtime=0))
        with self.assertRaises(UnicodeError):
            adapter.read_report(self.path, max_decoded_bytes=native.MAX_BYTES)

    def test_valid_compression_does_not_override_invalid_xml(self):
        for text in ('<testsuite>', report() + report()):
            with self.subTest(text=text[:20]):
                decoded, _ = self.write(text)
                summary = native.summarize(decoded, format='pytest-junit', exit_code=0,
                                           expected_tests=['tests.contract::test_control'])
                self.assertEqual(summary['status'], 'INCONCLUSIVE')

    def test_cli_keeps_real_exit_and_default_plain_behavior(self):
        self.write(report(True))
        with redirect_stdout(io.StringIO()) as output:
            result = native.main(['--log', str(self.path), '--format', 'pytest-junit',
                                  '--exit-code', '1', '--expect-test', 'tests.contract::test_control',
                                  '--pytest-report-encoding', 'gzip'])
        self.assertEqual(result, 1)
        summary = json.loads(output.getvalue())
        self.assertEqual((summary['passed'], summary['failed']), (1, 1))
        plain = self.root / 'junit.xml'
        plain.write_text(report(), encoding='utf-8')
        with redirect_stdout(io.StringIO()):
            self.assertEqual(native.main(['--log', str(plain), '--format', 'pytest-junit',
                                         '--exit-code', '0', '--expect-test', 'tests.contract::test_control']), 0)


class WriterHookTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.xml = types.ModuleType('_pytest.junitxml')
        # A synthetic reporter used only to check that its original XML writer
        # still runs, with a scoped opener and no replacement case construction.
        exec('class LogXML:\n'  # noqa: S102 -- literal fake module; no external input.
             ' def pytest_sessionfinish(self):\n'
             '  with open(self.path, "w", encoding="utf-8") as f:\n'
             '   f.write(self.text)\n', self.xml.__dict__)
        package = types.ModuleType('_pytest')
        package.junitxml = self.xml
        patched = patch.dict(sys.modules, {'_pytest': package, '_pytest.junitxml': self.xml})
        patched.start()
        self.addCleanup(patched.stop)
        self.config = types.SimpleNamespace(option=types.SimpleNamespace(xmlpath=str(self.root / 'junit.xml.gz')))

    def test_original_writer_and_state_restoration(self):
        adapter.pytest_configure(self.config)
        writer = self.xml.LogXML()
        writer.path = self.config.option.xmlpath
        writer.text = report()
        writer.pytest_sessionfinish()
        decoded, _ = adapter.read_report(writer.path, max_decoded_bytes=native.MAX_BYTES)
        self.assertEqual(decoded, writer.text)
        adapter.pytest_unconfigure(self.config)
        self.assertFalse(hasattr(self.xml, 'open'))
        self.assertFalse(hasattr(self.config, '_scout_junit_gzip_opener'))

    def test_adapter_does_not_redirect_unexpected_files_or_modes(self):
        adapter.pytest_configure(self.config)
        for path, mode, options in (
            (self.root / 'other', 'w', {'encoding': 'utf-8'}),
            (self.config.option.xmlpath, 'a', {'encoding': 'utf-8'}),
            (self.config.option.xmlpath, 'w', {'encoding': 'ascii'}),
        ):
            with self.subTest(path=path, mode=mode), \
                    self.assertRaisesRegex(ValueError, 'unexpected pytest'):
                self.xml.open(path, mode, **options)
        self.assertEqual(list(self.root.iterdir()), [])
        adapter.pytest_unconfigure(self.config)

    def test_foreign_opener_or_changed_writer_contract_rejects(self):
        sentinel = object()
        self.xml.open = sentinel
        with self.assertRaises(ValueError):
            adapter.pytest_configure(self.config)
        self.assertIs(self.xml.open, sentinel)
        del self.xml.open
        self.xml.LogXML.pytest_sessionfinish = lambda self: None
        with self.assertRaises(ValueError):
            adapter.pytest_configure(self.config)
        self.assertFalse(hasattr(self.xml, 'open'))

    def test_extension_required_and_no_double_install(self):
        self.config.option.xmlpath = str(self.root / 'plain.xml')
        with self.assertRaises(ValueError):
            adapter.pytest_configure(self.config)
        self.config.option.xmlpath += '.gz'
        adapter.pytest_configure(self.config)
        with self.assertRaises(ValueError):
            adapter.pytest_configure(self.config)
        adapter.pytest_unconfigure(self.config)


class SavedGzipComparisonTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.dirs = [self.root / name for name in ('baseline', 'candidate')]
        self.captures = []
        for directory, failed in zip(self.dirs, (True, False), strict=True):
            directory.mkdir()
            path = directory / 'junit.xml.gz'
            path.write_bytes(gzip.compress(report(failed).encode(), mtime=0))
            text, metadata = adapter.read_report(path, max_decoded_bytes=native.MAX_BYTES)
            capture = {
                'status': 'TESTS_FAILED' if failed else 'TESTS_PASSED', 'issues': [],
                'exit_code': int(failed), 'post_exit_group_cleanup_required': False,
                'process_backend': 'posix-process-group',
                'source_before': {'contract.py': '1' * 64}, 'source_after': {'contract.py': '1' * 64},
                'tool_sha256': '2' * 64, 'pytest_report_encoding': 'gzip',
                'test_report': {'path': '/unavailable/remote/copy.xml.gz', **metadata},
                'summary': native.summarize(text, format='pytest-junit', exit_code=int(failed),
                                            expected_tests=['tests.contract::test_control']),
            }
            (directory / 'result.json').write_text(json.dumps(capture))
            self.captures.append(capture)

    def compare(self):
        return native.compare_saved_regression(
            *self.dirs, format='pytest-junit', regressions=['tests.contract::test_regression'],
            controls=['tests.contract::test_control'], common_sources=['contract.py'])

    def test_saved_comparison_uses_fixed_local_path_and_decoded_digests(self):
        self.assertEqual(self.compare()['status'], 'MATCHED_REGRESSION_OBSERVED')

    def test_changed_stored_gzip_or_metadata_never_silently_passes(self):
        path = self.dirs[1] / 'junit.xml.gz'
        path.write_bytes(gzip.compress(report().encode(), mtime=1))
        with self.assertRaisesRegex(ValueError, 'differs from captured'):
            self.compare()

    def test_truncation_and_missing_gzip_do_not_use_stdout_or_plain_fallback(self):
        path = self.dirs[1] / 'junit.xml.gz'
        path.write_bytes(path.read_bytes()[:-1])
        with self.assertRaises(ValueError):
            self.compare()
        path.unlink()
        (self.dirs[1] / 'junit.xml').write_text(report())
        with self.assertRaises(ValueError):
            self.compare()

    def test_decoded_digest_and_byte_length_are_checked_in_direct_comparison(self):
        for key, value in [('decoded_sha256', 'f' * 64), ('decoded_bytes', 1), ('stored_bytes', 0)]:
            captures = json.loads(json.dumps(self.captures))
            captures[1]['test_report'][key] = value
            result = native.compare_captured_regression(
                *captures, report(True), report(), format='pytest-junit',
                regressions=['tests.contract::test_regression'], controls=['tests.contract::test_control'],
                common_sources=['contract.py'])
            self.assertEqual(result['status'], 'INCONCLUSIVE', key)

    def test_opt_in_cli_is_forwarded(self):
        with patch.object(runner, 'run', return_value={'status': 'TESTS_PASSED'}) as execute, \
                redirect_stdout(io.StringIO()):
            self.assertEqual(runner.main([
                '--cwd', '.', '--output', 'fresh', '--format', 'pytest-junit',
                '--source', 'contract.py=' + '1' * 64, '--expect-test', 'tests.contract::test_control',
                '--pytest-report-encoding', 'gzip', '--', sys.executable]), 0)
        self.assertEqual(execute.call_args.kwargs['pytest_report_encoding'], 'gzip')

    def test_capture_refuses_gzip_for_other_report_families_before_launch(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'a.py'
            source.write_bytes(b'pass\n')
            for value in ('gzip', 'zstd', None):
                with self.subTest(value=value), patch.object(runner.subprocess, 'Popen') as child:
                    with self.assertRaisesRegex(ValueError, 'supported only for pytest'):
                        runner.run(cwd=directory, output=Path(directory) / 'fresh',
                                   command=[sys.executable],
                                   sources=[('a.py', hashlib.sha256(source.read_bytes()).hexdigest())],
                                   format='rust-libtest', expected_tests=['contract'],
                                   pytest_report_encoding=value, native_windows=os.name == 'nt')
                    child.assert_not_called()


if __name__ == '__main__':
    unittest.main()
