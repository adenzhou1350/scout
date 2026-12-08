"""Module-qualified requests keep pinned source, ambiguity and read boundaries."""
import hashlib
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from scout_import_context import import_requests

PIN = "a" * 40
PATH = "pkg/experts/impl.py"
TARGET = "pkg/base.py"
QUERY = "definition(mk.Experts.supports)"


def request(raw, *, query=QUERY, files=None, blob=None, supplied=False, revision=PIN):
    data = raw.encode()
    actual = hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()
    packet = {"repo": "o/r", "sources": [{
        "url": f"https://raw.githubusercontent.com/o/r/{revision}/{PATH}",
        "text": "1: # supplied window", "start_line": 1, "end_line": 1,
    }]}
    if supplied:
        packet["sources"].append({
            "url": f"https://raw.githubusercontent.com/o/r/{PIN}/{TARGET}",
            "text": "1: # complete", "start_line": 1, "end_line": 1,
            "total_lines": 1, "truncated": False,
        })
    snapshot = {"commit": PIN, "files": files or [PATH, TARGET, "pkg/__init__.py"],
                "blobs": {PATH: actual if blob is None else blob}}
    cache = Mock(return_value=raw)
    value = import_requests(packet, snapshot, {"next_check": query}, cache)
    cache.assert_called_once_with("o/r", revision, PATH)
    return value


class ModuleAliasTests(unittest.TestCase):
    def test_explicit_module_aliases_preserve_class_and_member(self):
        for declaration in (
            "import pkg.base as mk",
            "from pkg import base as mk",
            "from .. import base as mk",
        ):
            with self.subTest(declaration=declaration):
                value = request(declaration + "\nraise AssertionError('do not execute source')\n")
                self.assertEqual(value, [{"path": TARGET, "hints": "Experts", "max_lines": 80,
                                         "request_hints": "definition(Experts.supports)"}])

    def test_rebinding_deferred_and_ambiguous_imports_abstain(self):
        prefix = "import pkg.base as mk\n"
        variants = (
            prefix + "mk = replacement\n",
            prefix + "del mk\n",
            prefix + "def f(mk): pass\n",
            prefix + "class mk: pass\n",
            prefix + "import pkg.other as mk\n",
            prefix + "from pkg.other import *\n",
            prefix + "try: pass\nexcept Exception as mk: pass\n",
            prefix + "match x:\n    case mk: pass\n",
            prefix + "mk.Experts = replacement\n",
            prefix + "mk.__dict__['Experts'] = replacement\n",
            "def f():\n    import pkg.base as mk\n",
            "if condition:\n    import pkg.base as mk\n",
            "import pkg as mk\n",
            "# mk is not an import\n",
        )
        for raw in variants:
            with self.subTest(raw=raw):
                self.assertEqual(request(raw), [])

    def test_no_unobserved_ambiguous_stale_or_already_supplied_target(self):
        raw = "import pkg.base as mk\n"
        for options in (
            {"files": [PATH, "pkg/__init__.py"]},
            {"files": [PATH, TARGET, "pkg/base/__init__.py", "pkg/__init__.py"]},
            {"blob": "b" * 40},
            {"blob": "b" * 40, "revision": "c" * 40},
            {"supplied": True},
        ):
            with self.subTest(options=options):
                self.assertEqual(request(raw, **options), [])
        self.assertEqual(request(raw, revision="c" * 40)[0]["path"], TARGET)

    def test_mixed_queries_and_explicit_ranges_do_not_get_silently_normalized(self):
        raw = "import pkg.base as mk\n"
        for query in (
            QUERY + " references(other)",
            QUERY + " repository_references(other, pkg)",
            QUERY + " definition(other)",
            QUERY + " lines 20-40",
        ):
            with self.subTest(query=query):
                self.assertEqual(request(raw, query=query), [])

    def test_from_module_class_alias_is_not_guessed_to_be_a_child_module(self):
        self.assertEqual(request(
            "from pkg.container import base as mk\n",
            files=[PATH, "pkg/__init__.py", "pkg/container.py", "pkg/container/base.py"],
        ), [])


if __name__ == "__main__":
    unittest.main()
