"""Offline import-context hints: no network, provider, source execution or GPU."""

import hashlib
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from scout_import_context import import_requests

COMMIT = "a" * 40


class ImportContextTests(unittest.TestCase):
    def test_large_cached_python_module_keeps_the_requested_import_member(self):
        raw = ("from .helper import Original as Alias\n"
               "raise AssertionError('source must not execute')\n"
               + "#" + "padding" * 20_000 + "\n")
        path, target = "pkg/read.py", "pkg/helper.py"
        data = raw.encode("utf8")
        self.assertGreater(len(data), 128 * 1024)
        self.assertLess(len(data), 256 * 1024)
        blob = hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()
        packet = {"repo": "o/r", "sources": [{
            "url": f"https://raw.githubusercontent.com/o/r/{COMMIT}/{path}",
            "text": "3: # partial source", "start_line": 3, "end_line": 3,
        }]}
        snapshot = {"commit": COMMIT, "files": [path, target], "blobs": {path: blob}}
        cache = Mock(return_value=raw)
        result = import_requests(packet, snapshot,
            {"next_check": "definition(Alias.apply)"}, cache)
        self.assertEqual(result, [{"path": target, "hints": "Original", "max_lines": 80,
                                  "request_hints": "definition(Original.apply)"}])
        cache.assert_called_once_with("o/r", COMMIT, path)

    def test_cached_import_module_remains_bounded_by_utf8_bytes(self):
        for padding in ("x" * (256 * 1024), "雪" * 90_000):
            with self.subTest(multibyte=padding.startswith("雪")):
                raw = "from .helper import helper\n#" + padding + "\n"
                packet = {"repo": "o/r", "sources": [{
                    "url": f"https://raw.githubusercontent.com/o/r/{COMMIT}/pkg/read.py",
                }]}
                snapshot = {"commit": COMMIT, "files": ["pkg/read.py", "pkg/helper.py"]}
                cache = Mock(return_value=raw)
                self.assertEqual(import_requests(packet, snapshot,
                    {"next_check": "definition(helper)"}, cache), [])
                cache.assert_called_once_with("o/r", COMMIT, "pkg/read.py")

    def test_named_external_test_import_preserves_the_original_definition(self):
        raw = "from pkg.helper import original as alias\ndef test_x():\n    assert alias()\n"
        path, target = "tests/test_helper.py", "pkg/helper.py"
        body = raw.encode()
        blob = hashlib.sha1(b"blob " + str(len(body)).encode() + b"\0" + body).hexdigest()
        packet = {"repo": "o/r", "sources": [{
            "url": f"https://raw.githubusercontent.com/o/r/{COMMIT}/{path}",
            "text": "3:     assert alias()", "start_line": 3, "end_line": 3,
        }]}
        snapshot = {"commit": COMMIT, "files": [path, target], "blobs": {path: blob}}
        cache = Mock(return_value=raw)
        result = import_requests(packet, snapshot,
            {"next_check": "definition(alias) for test_x in tests/test_helper.py"}, cache)
        self.assertEqual(result, [{"path": target, "hints": "original", "max_lines": 80,
                                   "request_hints": "definition(original)"}])
        cache.assert_called_once_with("o/r", COMMIT, path)
        for source, hint, blobs, files in (
            (raw, "definition(alias) for test_x", {path: "c" * 40}, [path, target]),
            (raw, "definition(alias) for test_x and test_y", {path: blob}, [path, target]),
            (raw, "definition(alias) definition(other) for test_x", {path: blob}, [path, target]),
            (raw, "definition(alias) for test_x", {path: blob}, [path]),
            (raw, "definition(alias) for test_x", {path: blob}, [path, target, "pkg/helper/__init__.py"]),
        ):
            with self.subTest(hint=hint, files=files, blobs=blobs):
                self.assertEqual(import_requests(packet, {**snapshot, "files": files, "blobs": blobs},
                    {"next_check": hint}, Mock(return_value=source)), [])
        for source in (
            raw.replace("def test_x():", "def test_x(alias):"),
            raw.replace("assert alias()", "alias = replacement\n    assert alias()"),
            raw.replace("def test_x():", "alias = replacement\ndef test_x():"),
            raw.replace("from pkg.helper import original as alias", "from pkg.helper import *"),
        ):
            body = source.encode()
            bound = hashlib.sha1(b"blob " + str(len(body)).encode() + b"\0" + body).hexdigest()
            self.assertEqual(import_requests(packet, {**snapshot, "blobs": {path: bound}},
                {"next_check": "definition(alias) for test_x"}, Mock(return_value=source)), [])
        packet["sources"].append({"url": f"https://raw.githubusercontent.com/o/r/{COMMIT}/{target}",
            "truncated": False, "start_line": 1, "end_line": 3, "total_lines": 3})
        self.assertEqual(import_requests(packet, snapshot,
            {"next_check": "definition(alias) for test_x"}, Mock(return_value=raw)), [])

    def blob_reuse_request(self, raw, *, path="pkg/read.py", target="pkg/helper.py",
                           files=None, blob=None, cached=None):
        old = "b" * 40
        packet = {"repo": "o/r", "sources": [{
            "url": f"https://raw.githubusercontent.com/o/r/{old}/{path}",
            "text": "prior partial excerpt",
        }]}
        body = raw.encode("utf-8")
        identity = hashlib.sha1(b"blob " + str(len(body)).encode() + b"\0" + body).hexdigest()
        snapshot = {"commit": COMMIT, "files": files or [path, target],
                    "blobs": {path: identity if blob is None else blob}}
        reader = Mock(return_value=raw if cached is None else cached)
        result = import_requests(packet, snapshot, {"next_check": "definition(helper)"}, reader)
        return result, reader, packet, snapshot

    def test_identical_old_python_blob_can_supply_current_import_hint(self):
        result, cache, packet, _ = self.blob_reuse_request(
            "# UTF-8 雪\nfrom .helper import helper\n"
        )
        self.assertEqual(result, [{"path": "pkg/helper.py", "hints": "helper", "max_lines": 80}])
        cache.assert_called_once_with("o/r", "b" * 40, "pkg/read.py")
        self.assertIn("/" + "b" * 40 + "/", packet["sources"][0]["url"])
        self.assertEqual(packet["sources"][0]["text"], "prior partial excerpt")

    def test_identical_old_ts_blob_retains_existing_js_target_rewrite(self):
        result, cache, _, _ = self.blob_reuse_request(
            "import {helper} from './helper.js';\n", path="src/read.ts", target="src/helper.ts"
        )
        self.assertEqual(result, [{"path": "src/helper.ts", "hints": "helper", "max_lines": 80}])
        cache.assert_called_once_with("o/r", "b" * 40, "src/read.ts")

    def test_changed_or_tampered_old_blob_is_not_an_import_basis(self):
        for blob, cached in (("c" * 40, None), (None, "from .other import helper\n")):
            with self.subTest(blob=blob, tampered=cached is not None):
                result, cache, _, _ = self.blob_reuse_request(
                    "from .helper import helper\n", blob=blob, cached=cached
                )
                self.assertEqual(result, [])
                cache.assert_called_once_with("o/r", "b" * 40, "pkg/read.py")

    def test_unbound_old_revision_still_abstains_without_cache_lookup(self):
        for blobs in ({}, {"pkg/read.py": None}, {"pkg/read.py": "not-a-blob"}):
            with self.subTest(blobs=blobs):
                _, _, packet, snapshot = self.blob_reuse_request("from .helper import helper\n")
                snapshot["blobs"] = blobs
                reader = Mock(side_effect=AssertionError("unbound old source must not be read"))
                self.assertEqual(import_requests(packet,snapshot,{"next_check":"definition(helper)"},reader), [])
                reader.assert_not_called()

    def test_blob_identity_does_not_restore_removed_import_target(self):
        result, _, _, _ = self.blob_reuse_request(
            "from .helper import helper\n", files=["pkg/read.py"]
        )
        self.assertEqual(result, [])

    def test_old_blob_cache_limits_remain_enforced(self):
        for raw in ("from .helper import helper\n", "\x00from .helper import helper\n",
                    "# 雪" * 60000 + "\nfrom .helper import helper\n"):
            with self.subTest(binary="\x00" in raw, bytes=len(raw.encode())):
                _, _, packet, snapshot = self.blob_reuse_request(raw)
                reader = Mock(return_value=None if raw.startswith("from") else raw)
                self.assertEqual(import_requests(packet,snapshot,{"next_check":"helper"},reader), [])
                reader.assert_called_once_with("o/r", "b" * 40, "pkg/read.py")

    def test_cached_old_source_is_not_executed(self):
        result, _, _, _ = self.blob_reuse_request(
            "from .helper import helper\nraise RuntimeError('do not execute source')\n"
        )
        self.assertEqual(result, [{"path":"pkg/helper.py","hints":"helper","max_lines":80}])

    def test_current_supplied_source_wins_over_matching_old_source(self):
        _, _, packet, snapshot = self.blob_reuse_request("from .helper import helper\n")
        packet["sources"].append({
            "url": f"https://raw.githubusercontent.com/o/r/{COMMIT}/pkg/read.py",
            "text": "new window",
        })
        reader = Mock(return_value="from .current import helper\n")
        snapshot["files"].append("pkg/current.py")
        result = import_requests(packet,snapshot,{"next_check":"definition(helper)"},reader)
        self.assertEqual(result, [{"path":"pkg/current.py","hints":"helper","max_lines":80}])
        reader.assert_called_once_with("o/r", COMMIT, "pkg/read.py")

    def test_explicit_supplied_module_after_issue_can_supply_import_hint(self):
        path = "pkg/wrapper.py"
        packet = {"repo": "o/r", "sources": [
            {"url": "https://github.com/o/r/issues/42", "text": "report"},
            {"url": f"https://raw.githubusercontent.com/o/r/{COMMIT}/{path}",
             "text": "190: borrowed_kernel[(n,)]()"},
        ]}
        snapshot = {"commit": COMMIT, "files": [path, "pkg/fused.py"]}
        cache = Mock(return_value="from .fused import borrowed_kernel\n")
        result = import_requests(packet, snapshot, {"next_check":
            "definition(borrowed_kernel) in pkg/wrapper.py"}, cache)
        self.assertEqual(result, [
            {"path": "pkg/fused.py", "hints": "borrowed_kernel", "max_lines": 80},
        ])
        cache.assert_called_once_with("o/r", COMMIT, path)

    def test_issue_first_import_selection_does_not_guess_a_source(self):
        for request, urls in (
            ("definition(borrowed_kernel)", [f"{COMMIT}/pkg/wrapper.py"]),
            ("definition(borrowed_kernel) wrapper.py", [
                f"{COMMIT}/pkg/wrapper.py", f"{COMMIT}/other/wrapper.py"]),
            ("definition(borrowed_kernel) wrapper.py", [f"{'b'*40}/pkg/wrapper.py"]),
            ("definition(borrowed_kernel) absent.py", [f"{COMMIT}/pkg/wrapper.py"]),
        ):
            with self.subTest(request=request, urls=urls):
                cache = Mock(side_effect=AssertionError("Must abstain before cache read"))
                packet = {"repo": "o/r", "sources": [
                    {"url": "https://github.com/o/r/issues/42", "text": "report"},
                    *[{"url": "https://raw.githubusercontent.com/o/r/" + url,
                       "text": "190: borrowed_kernel[(n,)]()"} for url in urls],
                ]}
                snapshot = {"commit": COMMIT, "files": [
                    "pkg/wrapper.py", "other/wrapper.py", "pkg/fused.py"]}
                self.assertEqual(import_requests(packet, snapshot,
                    {"next_check": request}, cache), [])
                cache.assert_not_called()

    def test_absolute_python_named_alias_uses_same_observed_package(self):
        result, cache, _, _ = self.requests(
            "from tilelang.jit.libgen import Generator as Schema\n",
            "Inspect Schema",
            path="tilelang/jit/adapter.py",
            files=[
                "tilelang/__init__.py",
                "tilelang/jit/adapter.py",
                "tilelang/jit/libgen.py",
            ],
        )
        self.assertEqual(
            result,
            [{"path": "tilelang/jit/libgen.py", "hints": "Generator", "max_lines": 80}],
        )
        cache.assert_called_once_with("o/r", COMMIT, "tilelang/jit/adapter.py")

    def test_absolute_python_src_and_python_layouts(self):
        for prefix in ("src/", "python/", "python/src/"):
            with self.subTest(prefix=prefix):
                result, _, _, _ = self.requests(
                    "from pkg.contracts import Schema\n",
                    "Schema",
                    path=prefix + "pkg/read.py",
                    files=[
                        prefix + "pkg/__init__.py",
                        prefix + "pkg/read.py",
                        prefix + "pkg/contracts.py",
                    ],
                )
                self.assertEqual(
                    result,
                    [
                        {
                            "path": prefix + "pkg/contracts.py",
                            "hints": "Schema",
                            "max_lines": 80,
                        }
                    ],
                )

    def test_deferred_absolute_python_import_is_an_acquisition_hint(self):
        result, _, _, _ = self.requests(
            "def run():\n    from pkg.contracts import Schema\n    return Schema()\n",
            "Schema",
            path="pkg/read.py",
            files=["pkg/__init__.py", "pkg/read.py", "pkg/contracts.py"],
        )
        self.assertEqual(
            result, [{"path": "pkg/contracts.py", "hints": "Schema", "max_lines": 80}]
        )

    def test_absolute_python_package_reexport_is_not_a_definition_claim(self):
        result, _, _, _ = self.requests(
            "from pkg.contracts import Schema\n",
            "Schema",
            path="pkg/read.py",
            files=["pkg/__init__.py", "pkg/read.py", "pkg/contracts/__init__.py"],
        )
        self.assertEqual(
            result,
            [{"path": "pkg/contracts/__init__.py", "hints": "Schema", "max_lines": 80}],
        )

    def test_direct_method_deferred_import_retains_requested_member(self):
        for declaration in ("def select(self):", "async def select(self):"):
            with self.subTest(declaration=declaration):
                raw = ("class Config:\n    " + declaration
                       + "\n        from pkg.contracts import Schema\n"
                       + "        return Schema.from_config({})\n")
                result, cache, _, _ = self.requests(
                    raw, "Inspect Schema.from_config and its actual caller",
                    path="pkg/read.py",
                    files=["pkg/__init__.py", "pkg/read.py", "pkg/contracts.py"],
                )
                self.assertEqual(result, [{"path": "pkg/contracts.py", "hints": "Schema",
                                          "max_lines": 80,
                                          "request_hints": "definition(Schema.from_config)"}])
                cache.assert_called_once_with("o/r", COMMIT, "pkg/read.py")

    def test_import_alias_member_uses_exported_name_in_target_reader(self):
        result, _, _, _ = self.requests(
            "class C:\n    def run(self):\n        from .contracts import Schema as Alias\n",
            "definition(Alias.from_config)", path="pkg/read.py",
            files=["pkg/read.py", "pkg/contracts.py"],
        )
        self.assertEqual(result, [{"path": "pkg/contracts.py", "hints": "Schema",
                                  "max_lines": 80,
                                  "request_hints": "definition(Schema.from_config)"}])

    def test_import_alias_definition_does_not_select_target_module_homonym(self):
        from kimi_scout_context import PublicContext

        request = "请求 definition(local_name)（read.py）"
        result, cache, _, _ = self.requests(
            "from .contracts import exported_name as local_name\n",
            request, path="pkg/read.py", files=["pkg/read.py", "pkg/contracts.py"],
        )
        self.assertEqual(len(result), 1)
        target = (
            "def local_name():\n    return 'unrelated homonym'\n\n"
            "def exported_name():\n    return 'selected export'\n"
        )
        reader = PublicContext.__new__(PublicContext)
        reader.source_body = Mock(return_value=(
            f"https://raw.githubusercontent.com/o/r/{COMMIT}/pkg/contracts.py", target,
        ))
        # Match ResearchProducer's existing fallback at the import hop.
        arguments = dict(result[0])
        arguments.setdefault("request_hints", request)
        observed = reader.source("o/r", COMMIT, **arguments)
        self.assertEqual(observed["requested_definition"]["name"], "exported_name")
        self.assertTrue(observed["requested_definition_complete"])
        self.assertIn("selected export", observed["text"])
        self.assertNotIn("unrelated homonym", observed["text"])
        cache.assert_called_once_with("o/r", COMMIT, "pkg/read.py")
        reader.source_body.assert_called_once_with("o/r", COMMIT, "pkg/contracts.py")

    def test_alias_definition_rewrite_requires_one_complete_explicit_target(self):
        for text in (
            "Inspect local_name", "definition(local_name", "xdefinition(local_name)",
            "definition(local_name) definition(other)",
            "definition(local_name) references(other)",
            "definition(local_name) definition(local_name)",
        ):
            with self.subTest(text=text):
                result, _, _, _ = self.requests(
                    "from .contracts import exported_name as local_name\n",
                    text, path="pkg/read.py", files=["pkg/read.py", "pkg/contracts.py"],
                )
                self.assertEqual(result, [{"path": "pkg/contracts.py",
                                          "hints": "exported_name", "max_lines": 80}])

    def static_package_request(self, package, *, blob=None, files=None):
        path, wrapper = "pkg/contracts/__init__.py", "pkg/read.py"
        result, _, packet, snapshot = self.requests(
            "from .contracts import API as Alias\n",
            "definition(Alias.from_config)", path=wrapper,
            files=files or [wrapper, path, "pkg/contracts/core.py"],
        )
        lines = package.splitlines()
        packet["sources"].append({
            "url": f"https://raw.githubusercontent.com/o/r/{COMMIT}/{path}",
            "start_line": 1, "end_line": len(lines), "total_lines": len(lines),
            "truncated": False, "text": package,
        })
        body = package.encode()
        snapshot["blobs"] = {path: blob or hashlib.sha1(
            b"blob " + str(len(body)).encode() + b"\0" + body
        ).hexdigest()}
        cache = Mock(side_effect=lambda repo, ref, target:
                     "from .contracts import API as Alias\n" if target == wrapper else package)
        result = import_requests(packet, snapshot,
            {"next_check": "definition(Alias.from_config)"}, cache)
        return result, cache

    def test_supplied_static_package_export_preserves_leaf_symbol(self):
        result, cache = self.static_package_request(
            "from .core import Original as API\n__all__ = ['API']\n"
        )
        self.assertEqual(result, [{"path": "pkg/contracts/core.py", "hints": "Original",
                                  "max_lines": 80,
                                  "request_hints": "definition(Original.from_config)"}])
        self.assertEqual(cache.call_count, 2)  # existing cached wrapper and package only

    def test_cached_static_export_does_not_need_a_prior_package_window(self):
        wrapper, package, leaf = "pkg/read.py", "pkg/contracts/__init__.py", "pkg/contracts/core.py"
        wrapper_raw = "from .contracts import API as Alias\n"
        package_raw = "from .core import Original as API\n__all__ = ['API']\n"
        result, _, packet, snapshot = self.requests(
            wrapper_raw, "definition(Alias.from_config)", path=wrapper,
            files=[wrapper, package, leaf],
        )
        self.assertEqual(result[0]["path"], package)
        body = package_raw.encode()
        snapshot["blobs"] = {package: hashlib.sha1(
            b"blob " + str(len(body)).encode() + b"\0" + body
        ).hexdigest()}
        cache = Mock(side_effect=lambda repo, ref, target: {
            wrapper: wrapper_raw, package: package_raw,
        }[target])
        original_packet = json.loads(json.dumps(packet))
        result = import_requests(packet, snapshot, {"next_check": "definition(Alias.from_config)"}, cache)
        self.assertEqual(result, [{"path": leaf, "hints": "Original", "max_lines": 80,
                                  "request_hints": "definition(Original.from_config)"}])
        self.assertEqual(packet, original_packet)
        self.assertEqual([call.args[2] for call in cache.call_args_list], [wrapper, package])

    def test_unsupplied_unverified_export_keeps_the_package_request(self):
        wrapper, package = "pkg/read.py", "pkg/contracts/__init__.py"
        wrapper_raw = "from .contracts import API as Alias\n"
        valid = "from .core import Original as API\n__all__ = ['API']\n"
        for case_index, (raw, wrong_blob, extra_files) in enumerate((
            (None, False, []),
            (valid, True, []),
            (valid + "API = replacement\n", False, []),
            (valid.replace("['API']", "make_exports()"), False, []),
            ("if flag:\n    from .core import API\n__all__ = ['API']\n", False, []),
            (valid + "from .other import *\n", False, []),
            (valid + "#" + "雪" * 90_000, False, []),
            (valid, False, ["pkg/contracts/core/__init__.py"]),
        )):
            with self.subTest(case_index=case_index):
                _, _, packet, snapshot = self.requests(wrapper_raw, "definition(Alias.from_config)",
                    path=wrapper, files=[wrapper, package, "pkg/contracts/core.py", *extra_files])
                body = (raw or valid).encode()
                snapshot["blobs"] = {package: "c" * 40 if wrong_blob else hashlib.sha1(
                    b"blob " + str(len(body)).encode() + b"\0" + body).hexdigest()}
                cache = Mock(side_effect=lambda repo, ref, target: wrapper_raw if target == wrapper else raw)
                result = import_requests(packet, snapshot, {"next_check": "definition(Alias.from_config)"}, cache)
                self.assertEqual(result, [{"path": package, "hints": "API", "max_lines": 80,
                                          "request_hints": "definition(API.from_config)"}])

    def test_cached_export_shortcut_requires_one_explicit_definition(self):
        wrapper, package = "pkg/read.py", "pkg/contracts/__init__.py"
        raw = "from .contracts import API as Alias\n"
        exported = "from .core import Original as API\n__all__ = ['API']\n"
        body = exported.encode()
        for hint in ("Alias.from_config", "definition(Alias.from_config) definition(other)"):
            with self.subTest(hint=hint):
                _, _, packet, snapshot = self.requests(raw, hint, path=wrapper,
                    files=[wrapper, package, "pkg/contracts/core.py"])
                snapshot["blobs"] = {package: hashlib.sha1(
                    b"blob " + str(len(body)).encode() + b"\0" + body).hexdigest()}
                cache = Mock(side_effect=lambda repo, ref, target: raw if target == wrapper else exported)
                self.assertEqual(import_requests(packet, snapshot, {"next_check": hint}, cache)[0]["path"], package)
                cache.assert_called_once_with("o/r", COMMIT, wrapper)

    def test_static_package_export_abstains_on_unbound_or_ambiguous_source(self):
        valid = "from .core import Original as API\n__all__ = ['API']\n"
        for package, blob, files in (
            (valid, "c" * 40, None),
            (valid + "API = replacement\n", None, None),
            (valid + "from .other import Other as API\n", None,
             ["pkg/read.py", "pkg/contracts/__init__.py", "pkg/contracts/core.py", "pkg/contracts/other.py"]),
            (valid + "from .other import *\n", None, None),
            (valid.replace("['API']", "make_exports()"), None, None),
            (valid.replace("['API']", "['Other']"), None, None),
            ("if flag:\n    from .core import API\n__all__ = ['API']\n", None, None),
            (valid, None, ["pkg/read.py", "pkg/contracts/__init__.py"]),
            (valid, None, ["pkg/read.py", "pkg/contracts/__init__.py",
                           "pkg/contracts/core.py", "pkg/contracts/core/__init__.py"]),
        ):
            with self.subTest(package=package, blob=blob, files=files):
                self.assertEqual(self.static_package_request(package, blob=blob, files=files)[0], [])

    def test_method_import_conflicts_and_nested_declarations_do_not_resolve(self):
        sources = [
            "class C:\n    def run(self):\n        from .a import Schema\n"
            "    def other(self):\n        from .b import Schema\n",
            "class C:\n    from .a import Schema\n",
            "class C:\n    class Nested:\n        def run(self):\n            from .a import Schema\n",
            "class C:\n    def run(self):\n        def nested():\n            from .a import Schema\n",
        ]
        for raw in sources:
            with self.subTest(raw=raw):
                self.assertEqual(self.requests(
                    raw, "Schema.from_config", path="pkg/read.py",
                    files=["pkg/read.py", "pkg/a.py", "pkg/b.py"],
                )[0], [])

    def test_ambiguous_or_compound_members_do_not_invent_a_single_method(self):
        for text in ("Schema.a and Schema.b", "other.Schema.a", "Schema.a.b"):
            with self.subTest(text=text):
                result, _, _, _ = self.requests(
                    "from .contracts import Schema\n", text,
                    path="pkg/read.py", files=["pkg/read.py", "pkg/contracts.py"],
                )
                self.assertEqual(result, [{"path": "pkg/contracts.py", "hints": "Schema",
                                          "max_lines": 80}])

    def test_absolute_relative_duplicate_binding_consumes_one_slot(self):
        result, _, _, _ = self.requests(
            "from pkg.contracts import Schema\nfrom .contracts import Schema\n",
            "Schema",
            path="pkg/read.py",
            files=["pkg/__init__.py", "pkg/read.py", "pkg/contracts.py"],
        )
        self.assertEqual(
            result, [{"path": "pkg/contracts.py", "hints": "Schema", "max_lines": 80}]
        )

    def test_absolute_python_external_namespace_and_ambiguous_roots_abstain(self):
        cases = [
            (
                "from external import Schema\n",
                "pkg/read.py",
                ["pkg/__init__.py", "pkg/read.py", "external.py"],
            ),
            (
                "from pkg.contracts import Schema\n",
                "pkg/read.py",
                ["pkg/read.py", "pkg/contracts.py"],
            ),
            (
                "from pkg.contracts import Schema\n",
                "pkg/read.py",
                [
                    "pkg/__init__.py",
                    "pkg/read.py",
                    "pkg/contracts.py",
                    "pkg/contracts/__init__.py",
                ],
            ),
            (
                "from pkg.contracts import Schema\n",
                "pkg/vendor/pkg/read.py",
                [
                    "pkg/__init__.py",
                    "pkg/contracts.py",
                    "pkg/vendor/pkg/__init__.py",
                    "pkg/vendor/pkg/read.py",
                    "pkg/vendor/pkg/contracts.py",
                ],
            ),
            (
                "import pkg.contracts as Schema\n",
                "pkg/read.py",
                ["pkg/__init__.py", "pkg/read.py", "pkg/contracts.py"],
            ),
            (
                "from pkg.contracts import Schema\n",
                "pkg/vendor/pkg/read.py",
                [
                    "pkg/__init__.py",
                    "pkg/contracts.py",
                    "pkg/vendor/pkg/__init__.py",
                    "pkg/vendor/pkg/read.py",
                ],
            ),
            (
                "from pkg.contracts import *\n",
                "pkg/read.py",
                ["pkg/__init__.py", "pkg/read.py", "pkg/contracts.py"],
            ),
        ]
        for raw, path, files in cases:
            with self.subTest(raw=raw, path=path, files=files):
                self.assertEqual(
                    self.requests(raw, "Schema", path=path, files=files)[0], []
                )

    def test_absolute_python_conflicting_bindings_still_abstain(self):
        raw = "from pkg.a import Schema\nfrom pkg.b import Schema\n"
        self.assertEqual(
            self.requests(
                raw,
                "Schema",
                path="pkg/read.py",
                files=["pkg/__init__.py", "pkg/read.py", "pkg/a.py", "pkg/b.py"],
            )[0],
            [],
        )

    def test_requested_same_file_identity_helper_precedes_an_import(self):
        raw = (
            'import {Schema} from "./contracts.js";\n'
            + "\n" * 28
            + """function sameRuntimeIdentity(expected, current) {
  return expected !== undefined && expected.dev === current.dev &&
    (process.platform !== "win32" || current.ino !== 0n);
}
"""
            + "\n" * 130
            + "sameRuntimeIdentity(previous, previous);\n"
        )
        result, cache, _, _ = self.requests(
            raw, "Inspect sameRuntimeIdentity and Schema"
        )
        self.assertEqual(
            result,
            [
                {"path": "src/read.ts", "start": 22, "max_lines": 80},
                {"path": "src/contracts.ts", "hints": "Schema", "max_lines": 80},
            ],
        )
        cache.assert_called_once_with("o/r", COMMIT, "src/read.ts")

    def test_local_definition_in_supplied_window_does_not_take_another_slot(self):
        raw = 'import {Schema} from "./contracts.js";\nfunction helper() {}\n'
        _, _, packet, snapshot = self.requests(raw)
        packet["sources"][0].update(start_line=1, end_line=2)
        cache = Mock(return_value=raw)
        result = import_requests(
            packet, snapshot, {"next_check": "helper and Schema"}, cache
        )
        self.assertEqual(
            result, [{"path": "src/contracts.ts", "hints": "Schema", "max_lines": 80}]
        )

    def test_python_local_free_function_uses_ownership_not_another_class_method(self):
        raw = (
            "class Owner:\n    def helper(self): pass\n\n"
            + "\n" * 10
            + "async def helper():\n    return False\n"
        )
        result, _, _, _ = self.requests(
            raw, "helper", path="pkg/read.py", files=["pkg/read.py"]
        )
        self.assertEqual(result, [{"path": "pkg/read.py", "start": 6, "max_lines": 80}])
        self.assertEqual(
            self.requests(
                raw, "Owner.helper", path="pkg/read.py", files=["pkg/read.py"]
            )[0],
            [],
        )
        self.assertEqual(
            self.requests(
                "class Owner:\n    def helper(self): pass\n",
                "helper",
                path="pkg/read.py",
                files=["pkg/read.py"],
            )[0],
            [],
        )

    def test_local_duplicates_overloads_and_import_collisions_abstain(self):
        for raw in (
            "function helper() {}\nfunction helper() {}",
            "function helper(x: string): boolean;\nfunction helper(x) {return true;}",
            'import {helper} from "./contracts.js";\nfunction helper() {}',
        ):
            self.assertEqual(self.requests(raw, "helper")[0], [])
        self.assertEqual(
            self.requests(
                "def helper(): pass\ndef helper(): pass",
                "helper",
                path="pkg/read.py",
                files=["pkg/read.py"],
            )[0],
            [],
        )

    def test_local_comments_literals_nested_functions_and_other_syntax_are_not_hints(
        self,
    ):
        raw = """/*
function helper() {}
*/
const text = `
function helper() {}
`;
function outer() {
  function helper() {}
}
"""
        self.assertEqual(self.requests(raw, "helper")[0], [])
        self.assertEqual(self.requests("const helper = () => true;", "helper")[0], [])
        self.assertEqual(self.requests("function helper() {", "helper")[0], [])
        self.assertEqual(
            self.requests("function helper() {}", "Inspect a different name")[0], []
        )

    def requests(
        self,
        raw,
        next_check="Inspect Schema and readVersion",
        *,
        path="src/read.ts",
        files=None,
        limit=2,
    ):
        packet = {
            "repo": "o/r",
            "sources": [
                {
                    "url": f"https://raw.githubusercontent.com/o/r/{COMMIT}/{path}",
                    "text": "100: window does not include the imports",
                }
            ],
        }
        snapshot = {
            "commit": COMMIT,
            "files": files or [path, "src/contracts.ts", "src/version.ts"],
        }
        cache = Mock(return_value=raw)
        result = import_requests(
            packet, snapshot, {"next_check": next_check}, cache, limit=limit
        )
        return result, cache, packet, snapshot

    def test_named_types_and_functions_replace_filename_guessing(self):
        result, cache, _, _ = (
            self.requests("""import type { Schema } from "./contracts.js";
import { readVersion } from "./version.js";
export function read() {}""")
        )
        self.assertEqual(
            result,
            [
                {"path": "src/contracts.ts", "hints": "Schema", "max_lines": 80},
                {"path": "src/version.ts", "hints": "readVersion", "max_lines": 80},
            ],
        )
        cache.assert_called_once_with("o/r", COMMIT, "src/read.ts")

    def test_aliases_use_observed_imported_name_not_untrusted_hint(self):
        result, _, _, _ = self.requests(
            'import Default, { type Original as Schema } from "./contracts.js";',
            "Schema",
        )
        self.assertEqual(result[0]["hints"], "Original")

    def test_order_and_budget_follow_explicit_missing_symbols(self):
        raw = 'import {Schema} from "./contracts.js"; import {readVersion} from "./version.js";'
        result, _, _, _ = self.requests(raw, "readVersion then Schema", limit=1)
        self.assertEqual([r["path"] for r in result], ["src/version.ts"])
        result, _, _, _ = self.requests(raw, "Schema Schema")
        self.assertEqual(len(result), 1)

    def test_comments_strings_and_imports_after_statements_not_guessed(self):
        raw = """/* import { Schema } from "./contracts.js"; */
// import { readVersion } from "./version.js";
const text = `import { Schema } from "./contracts.js";`;
import { readVersion } from "./version.js";"""
        self.assertEqual(self.requests(raw)[0], [])
        raw = (
            '"use client"; import "setup"; import path from "node:path";\n'
            'import { Schema } from "./contracts.js";'
        )
        self.assertEqual(self.requests(raw)[0][0]["path"], "src/contracts.ts")

    def test_bare_wildcard_escaped_and_missing_imports_abstain(self):
        for raw in (
            'import {Schema} from "package";',
            'import * as Schema from "./contracts.js";',
            'import {Schema} from "./missing.js";',
            'import {Schema} from "./contra\\x63ts.js";',
        ):
            self.assertEqual(self.requests(raw, "Schema")[0], [])

    def test_ambiguous_resolution_and_escape_abstain(self):
        raw = 'import {Schema} from "./contracts.js";'
        self.assertEqual(
            self.requests(
                raw, files=["src/read.ts", "src/contracts.ts", "src/contracts.js"]
            )[0],
            [],
        )
        self.assertEqual(
            self.requests(
                'import {Schema} from "../../contracts.js";',
                files=["src/read.ts", "contracts.ts"],
            )[0],
            [],
        )
        result, _, _, _ = self.requests(
            'import {Schema} from "../contracts.js";',
            files=["src/read.ts", "contracts.ts"],
        )
        self.assertEqual(result[0]["path"], "contracts.ts")

    def test_python_relative_alias_is_module_hint_not_installed_package_proof(self):
        raw = "from .contracts import Original as Schema\nfrom external import readVersion\n"
        result, _, _, _ = self.requests(
            raw, path="pkg/read.py", files=["pkg/read.py", "pkg/contracts.py"]
        )
        self.assertEqual(
            result, [{"path": "pkg/contracts.py", "hints": "Original", "max_lines": 80}]
        )
        self.assertEqual(self.requests("def broken(", path="pkg/read.py")[0], [])

    def test_deferred_relative_import_is_a_hint_not_an_arity_guess(self):
        raw = (
            "def helper(a):\n    from .runtime import size\n    return size(a)\n"
            "def run(a, out):\n    from .runtime import size\n    return size(a, out)\n"
        )
        result, cache, _, _ = self.requests(
            raw,
            "Inspect size signature",
            path="pkg/read.py",
            files=["pkg/read.py", "pkg/runtime.py"],
        )
        self.assertEqual(
            result, [{"path": "pkg/runtime.py", "hints": "size", "max_lines": 80}]
        )
        cache.assert_called_once_with("o/r", COMMIT, "pkg/read.py")

    def test_deferred_conditional_aliases_keep_ambiguity_and_scope_boundaries(self):
        raw = (
            "def run(flag):\n    if flag:\n        from .a import size\n"
            "    else:\n        from .b import size\n    return size()\n"
        )
        self.assertEqual(
            self.requests(
                raw,
                "size",
                path="pkg/read.py",
                files=["pkg/read.py", "pkg/a.py", "pkg/b.py"],
            )[0],
            [],
        )
        for owner in ("class Owner", "def inner()"):
            raw = f"def outer():\n    {owner}:\n        from .runtime import size\n"
            self.assertEqual(
                self.requests(
                    raw,
                    "size",
                    path="pkg/read.py",
                    files=["pkg/read.py", "pkg/runtime.py"],
                )[0],
                [],
            )
        raw = "async def run():\n    try:\n        from .runtime import size as helper\n    except ImportError:\n        raise\n"
        self.assertEqual(
            self.requests(
                raw,
                "helper",
                path="pkg/read.py",
                files=["pkg/read.py", "pkg/runtime.py"],
            )[0],
            [{"path": "pkg/runtime.py", "hints": "size", "max_lines": 80}],
        )

    def test_complete_export_module_is_not_requested_again(self):
        raw = "def run():\n    from .exports import size\n    return size()\n"
        _, _, packet, snapshot = self.requests(
            raw,
            "size",
            path="pkg/read.py",
            files=["pkg/read.py", "pkg/exports/__init__.py"],
        )
        supplied = {
            "url": f"https://raw.githubusercontent.com/o/r/{COMMIT}/pkg/exports/__init__.py",
            "start_line": 1,
            "end_line": 20,
            "total_lines": 20,
            "truncated": False,
        }
        packet["sources"].append(supplied)
        self.assertEqual(
            import_requests(
                packet, snapshot, {"next_check": "size"}, Mock(return_value=raw)
            ),
            [],
        )
        supplied["truncated"] = True
        self.assertEqual(
            import_requests(
                packet, snapshot, {"next_check": "size"}, Mock(return_value=raw)
            ),
            [{"path": "pkg/exports/__init__.py", "hints": "size", "max_lines": 80}],
        )

    def lazy_requests(self, export, *, files=None, complete=True, limit=2):
        raw = (
            "def run():\n    from .exports import size as helper\n    return helper()\n"
        )
        files = files or [
            "pkg/read.py",
            "pkg/exports/__init__.py",
            "pkg/exports/bf16/runtime.py",
        ]
        _, _, packet, snapshot = self.requests(
            raw, "helper", path="pkg/read.py", files=files
        )
        packet["sources"].append(
            {
                "url": f"https://raw.githubusercontent.com/o/r/{COMMIT}/pkg/exports/__init__.py",
                "start_line": 1,
                "end_line": 20,
                "total_lines": 20,
                "truncated": not complete,
            }
        )
        cache = Mock(
            side_effect=lambda repo, commit, path: (
                raw if path == "pkg/read.py" else export
            )
        )
        return (
            import_requests(
                packet, snapshot, {"next_check": "helper"}, cache, limit=limit
            ),
            cache,
            packet,
            snapshot,
        )

    LAZY_EXPORT = (
        '__all__ = ["size"]\n'
        "def __getattr__(name):\n"
        "    if name in __all__:\n"
        "        from .bf16 import runtime\n"
        "        return getattr(runtime, name)\n"
        "    raise AttributeError(name)\n"
    )

    def test_complete_lazy_export_points_to_observed_module_once(self):
        requests, cache, _, _ = self.lazy_requests(self.LAZY_EXPORT, limit=1)
        self.assertEqual(
            requests,
            [{"path": "pkg/exports/bf16/runtime.py", "hints": "size", "max_lines": 80}],
        )
        self.assertEqual(cache.call_count, 2)
        cache.assert_any_call("o/r", COMMIT, "pkg/exports/__init__.py")

    def test_lazy_export_not_yet_supplied_remains_first_request(self):
        requests, cache, _, _ = self.lazy_requests(self.LAZY_EXPORT, complete=False)
        self.assertEqual(
            requests,
            [{"path": "pkg/exports/__init__.py", "hints": "size", "max_lines": 80}],
        )
        cache.assert_called_once_with("o/r", COMMIT, "pkg/read.py")

    def test_lazy_export_missing_ambiguous_or_escaping_tree_target_abstains(self):
        base = ["pkg/read.py", "pkg/exports/__init__.py"]
        for files in (
            base,
            base
            + ["pkg/exports/bf16/runtime.py", "pkg/exports/bf16/runtime/__init__.py"],
        ):
            self.assertEqual(self.lazy_requests(self.LAZY_EXPORT, files=files)[0], [])
        escape = self.LAZY_EXPORT.replace("from .bf16", "from ....bf16")
        self.assertEqual(self.lazy_requests(escape)[0], [])

    def test_lazy_export_unsupported_dynamic_or_invalid_source_is_not_guessed(self):
        variants = [
            None,
            "\x00",
            "x" * 131073,
            "def broken(:",
            "",
            self.LAZY_EXPORT.replace('["size"]', "get_names()"),
            self.LAZY_EXPORT.replace('["size"]', '["another"]'),
            self.LAZY_EXPORT.replace("return getattr(runtime, name)", "return"),
            self.LAZY_EXPORT.replace(
                "getattr(runtime, name)", "getattr(runtime, name, None)"
            ),
            self.LAZY_EXPORT.replace("from .bf16", "from external.bf16"),
            self.LAZY_EXPORT.replace(
                "return getattr(runtime, name)", "return globals()[name]"
            ),
            self.LAZY_EXPORT.replace("name in __all__", 'name == "size"'),
            self.LAZY_EXPORT + '__all__ = ["size"]\n',
            self.LAZY_EXPORT + "def __getattr__(name): return None\n",
        ]
        for raw in variants:
            with self.subTest(raw=str(raw)[:80]):
                self.assertEqual(self.lazy_requests(raw)[0], [])

    def test_lazy_export_alias_and_relative_module_import_are_hints(self):
        export = self.LAZY_EXPORT.replace(
            "from .bf16 import runtime", "from .bf16 import runtime as impl"
        ).replace("getattr(runtime, name)", "getattr(impl, name)")
        self.assertEqual(self.lazy_requests(export)[0][0]["hints"], "size")
        export = self.LAZY_EXPORT.replace(
            "from .bf16 import runtime", "from . import runtime"
        )
        files = ["pkg/read.py", "pkg/exports/__init__.py", "pkg/exports/runtime.py"]
        self.assertEqual(
            self.lazy_requests(export, files=files)[0][0]["path"],
            "pkg/exports/runtime.py",
        )

    def test_lazy_export_complete_implementation_is_not_requested_again(self):
        _, cache, packet, snapshot = self.lazy_requests(self.LAZY_EXPORT)
        packet["sources"].append(
            {
                "url": f"https://raw.githubusercontent.com/o/r/{COMMIT}/pkg/exports/bf16/runtime.py",
                "start_line": 1,
                "end_line": 10,
                "total_lines": 10,
                "truncated": False,
            }
        )
        self.assertEqual(
            import_requests(packet, snapshot, {"next_check": "helper"}, cache), []
        )

    def test_revision_and_url_mismatch_do_not_even_read_cache(self):
        _, _, packet, snapshot = self.requests("")
        for url in (
            packet["sources"][0]["url"].replace(COMMIT, "b" * 40),
            packet["sources"][0]["url"] + "?q=1",
            packet["sources"][0]["url"].replace("o/r", "evil/r"),
        ):
            packet["sources"][0]["url"] = url
            cache = Mock(side_effect=AssertionError("must not read cache"))
            self.assertEqual(
                import_requests(packet, snapshot, {"next_check": "Schema"}, cache), []
            )
            cache.assert_not_called()

    def test_missing_hints_or_cache_large_and_binary_source_abstain(self):
        for raw in (None, "x" * 131073, "\x00", ""):
            self.assertEqual(self.requests(raw)[0], [])
        self.assertEqual(
            self.requests('import {Schema} from "./contracts.js";', "no symbol")[0], []
        )
        with self.assertRaises(ValueError):
            self.requests("", limit=True)


if __name__ == "__main__":
    unittest.main()
