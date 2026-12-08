"""Cached, bounded test-window selection; no provider, GitHub or test execution."""
import hashlib
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from scout_audit_context import contextual_python_test


class ChangedPackageWindowTests(unittest.TestCase):
    def setUp(self):
        self.commit = 'a' * 40
        self.path = 'tests/quantization/test_online.py'
        self.prefix = f'https://raw.githubusercontent.com/owner/repo/{self.commit}/'
        self.primary = {
            'url': self.prefix + 'pkg/quantization/online/nvfp4.py',
            'text': '163: def quantize_weight(weight):\n164:     return packed',
        }
        self.source = {'url': self.prefix + self.path, 'text': '1: original header',
                       'start_line': 1, 'end_line': 1, 'total_lines': 1}

    def select(self, body, *, blob=None, primary=None):
        raw = body.encode()
        expected = hashlib.sha1(b'blob ' + str(len(raw)).encode() + b'\0' + raw).hexdigest()
        snapshot = {'commit': self.commit, 'files': [self.path],
                    'blobs': {self.path: blob or expected}}

        class CacheOnly:
            def cached_source_text(inner, repo, commit, path):
                self.assertEqual((repo, commit, path), ('owner/repo', self.commit, self.path))
                return body

            def source(inner, *args, **kwargs):
                self.fail('selector must not fetch another source window')

        return contextual_python_test(CacheOnly(), 'owner/repo', snapshot, self.path,
                                      self.source, primary or self.primary)

    def test_selected_window_contains_decorators_call_and_assertions(self):
        body = ('from pkg.quantization.online.nvfp4 import quantize_weight\n'
                + '\n' * 85 + '@pytest.mark.parametrize("device", ["cpu", "cuda"])\n'
                + 'def test_cpu_staging(device):\n'
                + '    result = quantize_weight(device)\n'
                + '    assert result.is_cuda\n')
        selected = self.select(body)
        self.assertIn('@pytest.mark.parametrize', selected['text'])
        self.assertIn('assert result.is_cuda', selected['text'])
        self.assertEqual(selected['test_context']['test'], 'test_cpu_staging')
        self.assertLessEqual(selected['end_line'] - selected['start_line'] + 1, 70)

    def test_import_alias_retains_the_actual_test(self):
        selected = self.select('from pkg.quantization.online.nvfp4 import quantize_weight as q\n'
                               'def test_quantize():\n    assert q(1)\n')
        self.assertEqual(selected['test_context']['test'], 'test_quantize')

    def test_ambiguous_callers_preserve_ordinary_window(self):
        body = ('from pkg.quantization.online.nvfp4 import quantize_weight\n'
                'def test_one():\n    quantize_weight(1)\n'
                'def test_two():\n    quantize_weight(2)\n')
        self.assertIs(self.select(body), self.source)

    def test_other_import_helper_and_attribute_calls_are_not_direct_links(self):
        for body in (
                'from another import quantize_weight\ndef test_one():\n    quantize_weight(1)\n',
                'from pkg.quantization.online.nvfp4 import quantize_weight\ndef helper():\n    quantize_weight(1)\n',
                'import pkg.quantization.online.nvfp4 as q\ndef test_one():\n    q.quantize_weight(1)\n'):
            with self.subTest(body=body):
                self.assertIs(self.select(body), self.source)

    def test_corrupt_cache_invalid_syntax_or_missing_primary_definition_abstain(self):
        body = ('from pkg.quantization.online.nvfp4 import quantize_weight\n'
                'def test_one():\n    quantize_weight(1)\n')
        self.assertIs(self.select(body, blob='b' * 40), self.source)
        self.assertIs(self.select('invalid ('), self.source)
        self.assertIs(self.select(body, primary={**self.primary, 'text': '163: return packed'}), self.source)

    def test_complete_test_must_fit_existing_line_budget(self):
        body = ('from pkg.quantization.online.nvfp4 import quantize_weight\n'
                'def test_one():\n    quantize_weight(1)\n' + '    pass\n' * 70)
        self.assertIs(self.select(body), self.source)

    def test_existing_test_body_is_not_replaced(self):
        body = ('from pkg.quantization.online.nvfp4 import quantize_weight\n'
                'def test_already_selected():\n    assert 1\n'
                'def test_direct_caller():\n    quantize_weight(1)\n')
        self.source.update(start_line=2, end_line=3)
        self.assertIs(self.select(body), self.source)


if __name__ == '__main__':
    unittest.main()
