"""Extraction boundaries: real local modules/assets, not compatibility stubs."""
import ast
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / 'scripts'


class StandaloneCheckoutTests(unittest.TestCase):
    def test_local_imports_resolve_without_kernel_checkout(self):
        local = {p.stem for p in SCRIPTS.glob('*.py')}
        optional = {'httpx', 'kosong', 'loguru', 'fcntl', 'msvcrt', '_pytest', 'pynvml'}
        missing = set()
        for path in SCRIPTS.glob('*.py'):
            for node in ast.walk(ast.parse(path.read_bytes())):
                if isinstance(node, ast.Import):
                    names = [a.name.split('.')[0] for a in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module:
                    names = [node.module.split('.')[0]]
                else:
                    continue
                for name in names:
                    if name in local or name in optional or name in sys.stdlib_module_names:
                        continue
                    missing.add((path.name, name))
        self.assertEqual(missing, set())
        self.assertFalse((SCRIPTS / 'kernel_opt.py').exists())
        self.assertFalse((ROOT / 'hardware').exists())

    def test_discovery_imports_do_not_require_optional_nvml(self):
        code = (
            "import sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "sys.modules['pynvml'] = None\n"
            "import kimi_scout\n"
            "import kimi_scout_research\n"
            "import scout_native_nvml\n"
            "assert sys.modules['pynvml'] is None\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run(
                [sys.executable, '-I', '-B', '-c', code, str(SCRIPTS)],
                cwd=directory, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_assets_and_local_knowledge_are_present(self):
        for path in ('scripts/kimi_scout_dashboard.html',
                     'templates/kimi-scout-research.json',
                     'tests/fixtures/gtest_xml_observed.json',
                     'tests/fixtures/gtest_reporter_control.cpp'):
            self.assertTrue((ROOT / path).is_file(), path)
        self.assertGreater(len(list((ROOT / 'knowledge/lessons').glob('*.json'))), 0)

    def test_init_status_use_fresh_root_without_provider_or_kernel(self):
        with tempfile.TemporaryDirectory() as directory:
            for action in ('init', 'status'):
                result = subprocess.run(
                    [sys.executable, '-B', str(SCRIPTS / 'kimi_scout.py'),
                     '--root', directory, action],
                    cwd=directory, capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((Path(directory) / 'scout.sqlite').is_file())


if __name__ == '__main__':
    unittest.main()
