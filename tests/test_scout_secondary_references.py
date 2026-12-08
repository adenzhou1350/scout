"""Already-supplied secondary references, without model-created fetch targets."""

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from scout_symbol_references import reference_requests


class SecondaryReferencesTests(unittest.TestCase):
    def setUp(self):
        self.repo, self.sha = "a/b", "a" * 40
        self.primary = "src/caller.ts"
        self.secondary = "src/worker.ts"
        self.packet = {
            "repo": self.repo,
            "sources": [
                self.source(self.primary, 1, 80),
                self.source(self.secondary, 1, 80),
            ],
        }
        self.snapshot = {"commit": self.sha, "files": [self.primary, self.secondary]}
        self.raw = (
            "// service is a comment\n"
            + "\n" * 180
            + "service() { binding.service(); }\n"
        )
        self.cache = Mock(return_value=self.raw)

    def source(self, path, first, last):
        return {
            "url": f"https://raw.githubusercontent.com/{self.repo}/{self.sha}/{path}",
            "start_line": first,
            "end_line": last,
        }

    def request(self, text):
        return reference_requests(
            self.packet, self.snapshot, {"next_check": text}, self.cache
        )

    def test_full_path_replaces_primary_cache_lookup(self):
        result = self.request("references(service) in src/worker.ts")
        self.assertEqual(
            result, [{"path": self.secondary, "start": 174, "max_lines": 80}]
        )
        self.cache.assert_called_once_with(self.repo, self.sha, self.secondary)

    def test_unique_basename_in_multilingual_request(self):
        result = self.request("references(service) 于 worker.ts：查看实现")
        self.assertEqual(result[0]["path"], self.secondary)

    def test_explicit_primary_and_no_filename_preserve_default(self):
        for text in ("references(service)", "references(service) in src/caller.ts"):
            with self.subTest(text=text):
                self.cache.reset_mock()
                self.assertEqual(self.request(text)[0]["path"], self.primary)
                self.cache.assert_called_once_with(self.repo, self.sha, self.primary)

    def test_unique_supplied_symbol_selects_secondary_without_extra_cache_reads(self):
        self.packet["sources"][1]["text"] = "21: service();"
        self.assertEqual(self.request("references(service)")[0]["path"], self.secondary)
        self.cache.assert_called_once_with(self.repo, self.sha, self.secondary)

    def test_two_symbols_require_one_path_with_both_observed_hints(self):
        self.packet["sources"][1]["text"] = "21: service();\n22: owner();"
        self.assertEqual(
            self.request("references(service) references(owner)")[0]["path"], self.secondary
        )
        self.cache.assert_called_once_with(self.repo, self.sha, self.secondary)

    def test_multiple_excerpt_hints_for_one_encoded_path_are_not_ambiguous(self):
        path = "src/worker file.ts"
        source = self.source("src/worker%20file.ts", 1, 80)
        self.packet["sources"][1] = {**source, "text": "21: service();"}
        self.packet["sources"].append({**source, "text": "22: owner();"})
        self.snapshot["files"][1] = path
        self.assertEqual(
            self.request("references(service) references(owner)")[0]["path"], path
        )
        self.cache.assert_called_once_with(self.repo, self.sha, path)

    def test_ambiguous_partial_and_substring_hints_keep_primary(self):
        for first, second in (
            ("service()", "service()"),
            ("", "service_name()"),
            ("service()", "owner()"),
        ):
            with self.subTest(first=first, second=second):
                self.packet["sources"][0]["text"] = first
                self.packet["sources"][1]["text"] = second
                self.cache.reset_mock()
                request = "references(service)"
                if second == "owner()":
                    request += " references(owner)"
                self.assertEqual(self.request(request)[0]["path"], self.primary)
                self.cache.assert_called_once_with(self.repo, self.sha, self.primary)

    def test_explicit_filename_precedes_excerpt_hint(self):
        self.packet["sources"][1]["text"] = "service()"
        self.assertEqual(
            self.request("references(service) in src/caller.ts")[0]["path"], self.primary
        )

    def test_excerpt_hint_caps_and_nontext_do_not_expand_cache_scope(self):
        for text in (" " * 9000 + "service()", None, {"symbol": "service"}):
            with self.subTest(text=str(text)[:40]):
                self.packet["sources"][1]["text"] = text
                self.cache.reset_mock()
                self.assertEqual(self.request("references(service)")[0]["path"], self.primary)
                self.cache.assert_called_once_with(self.repo, self.sha, self.primary)
        self.packet["sources"] += [self.source("other/filler.ts", 1, 80)] * 6
        self.packet["sources"].append({**self.source("other/late.ts", 1, 80),
                                       "text": "service()"})
        self.snapshot["files"].append("other/late.ts")
        self.cache.reset_mock()
        self.assertEqual(self.request("references(service)")[0]["path"], self.primary)
        self.cache.assert_called_once_with(self.repo, self.sha, self.primary)

    def test_invalid_secondary_hint_never_selects_a_new_fetch_target(self):
        original = self.packet["sources"][1]["url"]
        for url in (
            original.replace("raw.githubusercontent.com", "evil.invalid"),
            original + "?override=1",
            original + "#override",
            original.replace(self.sha, "b" * 40),
            original.replace(self.secondary, "src/unobserved.ts"),
        ):
            with self.subTest(url=url):
                self.packet["sources"][1].update(url=url, text="service()")
                self.cache.reset_mock()
                self.assertEqual(self.request("references(service)")[0]["path"], self.primary)
                self.cache.assert_called_once_with(self.repo, self.sha, self.primary)

    def test_native_member_hint_exposes_fixed_array_declaration(self):
        path = "csrc/cpu/shm.cpp"
        self.packet["sources"][1] = self.source(path, 240, 297)
        self.packet["sources"][1]["text"] = (
            '241: SHMManager() : _shm_names({""}) {}'
        )
        self.snapshot["files"][1] = path
        self.cache.return_value = (
            "\n" * 238 + 'class SHMManager {\n  SHMManager() : _shm_names({""}) {}\n'
            + "\n" * 150
            + "  std::array<std::string, MAX_SHM_RANK_NUM> _shm_names;\n};\n"
            + "\n" * 400 + "void use() { SHMManager::get_instance(); }\n"
        )
        requests = self.request("references(_shm_names) references(SHMManager)")
        self.assertEqual(requests, [
            {"path": path, "start": 383, "max_lines": 80},
            {"path": path, "start": 785, "max_lines": 80},
        ])
        self.cache.assert_called_once_with(self.repo, self.sha, path)

    def test_native_two_symbol_windows_follow_request_order_and_limit(self):
        self.secondary = "src/worker.cpp"
        self.packet["sources"][1] = self.source(self.secondary, 1, 80)
        self.packet["sources"][1]["text"] = "service(owner);"
        self.snapshot["files"][1] = self.secondary
        self.cache.return_value = (
            "\n" * 100 + "void service();\n" + "\n" * 100
            + "void owner();\n" + "\n" * 100 + "void service();\n"
        )
        request = {"next_check": "references(owner) references(service)"}
        self.assertEqual(reference_requests(
            self.packet, self.snapshot, request, self.cache, limit=1
        ), [{"path": self.secondary, "start": 194, "max_lines": 80}])
        self.assertEqual([r['start'] for r in reference_requests(
            self.packet, self.snapshot, request, self.cache
        )], [194, 295])

    def test_all_shown_secondary_fragments_are_excluded(self):
        self.packet["sources"].append(self.source(self.secondary, 160, 200))
        self.assertEqual(self.request("references(service) in src/worker.ts"), [])
        self.cache.assert_called_once_with(self.repo, self.sha, self.secondary)

    def test_two_named_paths_and_ambiguous_basename_abstain(self):
        self.assertEqual(
            self.request("references(service) in src/worker.ts and src/caller.ts"), []
        )
        self.assertEqual(
            self.request("references(service) in src/worker.ts and caller.ts"), []
        )
        self.packet["sources"].append(self.source("other/worker.ts", 1, 80))
        self.snapshot["files"].append("other/worker.ts")
        self.assertEqual(self.request("references(service) in worker.ts"), [])
        self.cache.assert_not_called()
        # A full path disambiguates the two already-supplied basenames.
        self.assertEqual(
            self.request("references(service) in src/worker.ts")[0]["path"],
            self.secondary,
        )

    def test_drift_absent_tree_untrusted_host_and_missing_cache_abstain(self):
        original = self.packet["sources"][1]["url"]
        for url in (
            original.replace(self.sha, "b" * 40),
            original.replace("raw.githubusercontent.com", "evil.invalid"),
            original + "?override=1",
        ):
            with self.subTest(url=url):
                self.packet["sources"][1]["url"] = url
                self.assertEqual(
                    self.request("references(service) in src/worker.ts"), []
                )
        self.cache.assert_not_called()
        self.packet["sources"][1]["url"] = original
        self.snapshot["files"].remove(self.secondary)
        self.assertEqual(self.request("references(service) in src/worker.ts"), [])
        self.cache.assert_not_called()
        self.snapshot["files"].append(self.secondary)
        self.cache.return_value = None
        self.assertEqual(self.request("references(service) in src/worker.ts"), [])

    def test_unobserved_filename_does_not_create_target(self):
        self.request("references(service) in src/new-worker.ts")
        self.cache.assert_called_once_with(self.repo, self.sha, self.primary)

    def test_unsupported_secondary_syntax_and_strings_are_not_evidence(self):
        for raw in (
            "const ratio = value / count; service();",
            'const text = "service";',
        ):
            self.cache.return_value = raw
            self.assertEqual(self.request("references(service) in src/worker.ts"), [])

    def test_producer_emits_requested_secondary_not_unrelated_search(self):
        self.check_emitted_secondary("references(service) in src/worker.ts")

    def test_producer_emits_unique_excerpt_secondary_within_same_read_budget(self):
        self.packet["sources"][1]["text"] = "21: service();"
        self.check_emitted_secondary("references(service)")

    def check_emitted_secondary(self, request):
        import kimi_scout as scout
        from kimi_scout_context import PublicContext
        from kimi_scout_research import ResearchProducer

        raw = (
            "// service is a comment\n"
            + "\n" * 180
            + "service() { binding.service(); }\n"
        )
        body = raw.encode("utf-8")
        blob = hashlib.sha1(b"blob " + str(len(body)).encode() + b"\0" + body).hexdigest()
        snapshot = {**self.snapshot, "blobs": {p: blob for p in self.snapshot["files"]}}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scout.initialize(root)
            config = root / "config.json"
            spec = {
                "repo": self.repo,
                "source_prefixes": ["src/"],
                "question": "Inspect lifecycle",
            }
            scout.write_json(
                config,
                {
                    "objective": "Read observed evidence",
                    "queue_target": 4,
                    "repos": [spec],
                },
            )
            reader = PublicContext(root)
            producer = ResearchProducer(root, config, context=reader)
            sources = [
                {"text": "1: // already supplied source fragment", **s}
                for s in self.packet["sources"]
            ]
            producer.emit("old", spec, sources, "source_audit")
            with scout.connect(root) as db:
                db.execute(
                    "UPDATE jobs SET state='NEEDS_CONTEXT',finished=1,result=?",
                    (
                        json.dumps(
                            {
                                "analysis": {
                                    "title": "Inspect worker service",
                                    "hypothesis": "Unverified lifecycle",
                                    "decision": "needs_context",
                                    "next_check": request,
                                    "evidence": [],
                                }
                            }
                        ),
                    ),
                )
            with (
                patch.object(reader, "snapshot", return_value=snapshot),
                patch.object(reader, "cached_source_text", return_value=raw) as cached,
                patch.object(reader, "_read", return_value=raw) as fetch,
                patch.object(reader, "duplicate_sources", return_value=[]),
                patch.object(reader, "source", wraps=reader.source) as reads,
            ):
                self.assertTrue(producer.followup(spec, {}))
                # Selectors may consult the same cache again. The contract is
                # the pinned target and emitted reads, not one accessor call.
                self.assertTrue(cached.called)
                cached.assert_any_call(self.repo, self.sha, self.secondary)
                self.assertLessEqual(len(cached.call_args_list), 8)
                self.assertTrue(all(call.args[:2] == (self.repo, self.sha)
                                    and call.args[2] in snapshot["files"]
                                    and not call.kwargs for call in cached.call_args_list))
                self.assertEqual(reads.call_count, 1)
                self.assertEqual(fetch.call_count, 1)
            with scout.connect(root) as db:
                emitted = json.loads(
                    db.execute(
                        "SELECT packet FROM jobs ORDER BY created DESC LIMIT 1"
                    ).fetchone()[0]
                )
            fragments = [
                s for s in emitted["sources"] if s["url"].endswith(self.secondary)
            ]
            self.assertEqual(len(fragments), 1)
            self.assertIn("binding.service()", fragments[0]["text"])
            self.assertEqual(fragments[0]["start_line"], 174)
            self.assertLessEqual(len(fragments[0]["text"].splitlines()), 80)

    def test_cached_accessor_never_fetches_and_checks_exact_identity_and_budget(self):
        from kimi_scout_context import PublicContext

        with tempfile.TemporaryDirectory() as directory:
            reader = PublicContext(Path(directory))
            url = self.packet["sources"][1]["url"]
            for data, expected in (
                ({"url": url, "text": "service();"}, "service();"),
                ({"url": url.replace(self.sha, "b" * 40), "text": "service();"}, None),
                ({"url": url, "text": "x" * 131073}, None),
                ({"url": url, "text": "\u754c" * 50000}, None),
                (None, None),
            ):
                with (
                    self.subTest(expected=expected),
                    patch.object(reader, "_load", return_value=data),
                    patch.object(
                        reader, "_read", side_effect=AssertionError("must not fetch")
                    ),
                ):
                    self.assertEqual(
                        reader.cached_source_text(self.repo, self.sha, self.secondary),
                        expected,
                    )

    def test_cached_accessor_rejects_model_created_revision_or_unsafe_path(self):
        from kimi_scout_context import PublicContext

        with tempfile.TemporaryDirectory() as directory:
            reader = PublicContext(Path(directory))
            for revision, path in (
                ("main", self.secondary),
                (self.sha, "../private.ts"),
                (self.sha, "src\\worker.ts"),
            ):
                with (
                    self.subTest(revision=revision, path=path),
                    patch.object(reader, "_load") as load,
                ):
                    with self.assertRaises(ValueError):
                        reader.cached_source_text(self.repo, revision, path)
                    load.assert_not_called()


class OwnedPythonLocalReferencesTests(unittest.TestCase):
    """A local construction must not be replaced by same-spelled sibling uses."""

    def setUp(self):
        self.repo, self.sha = "a/b", "a" * 40
        self.path, self.other = "pkg/op.py", "other/op.py"
        self.raw = (
            "def sibling():\n    local_offset = 900\n    return local_offset\n"
            + "\n" * 100
            + "def subject(lane, width):\n"
            + "\n" * 100
            + "    local_offset = lane % width\n"
            + "\n" * 25
            + "    return local_offset + width * 0\n"
            + "\n" * 100
            + "def later():\n    local_offset = 901\n    return local_offset\n"
        )
        self.lines = self.raw.splitlines()
        self.use = next(i for i, line in enumerate(self.lines, 1)
                        if line == "    return local_offset + width * 0")
        self.sources = [self.fragment(self.use, self.use), {
            "url": self.url(self.other), "start_line": 1, "end_line": 1,
            "text": "1: # unrelated source",
        }]
        self.blob = hashlib.sha1(b"blob " + str(len(self.raw.encode())).encode()
                                 + b"\0" + self.raw.encode()).hexdigest()
        self.snapshot = {"commit": self.sha, "files": [self.path, self.other],
                         "blobs": {self.path: self.blob}}
        self.cache = Mock(side_effect=lambda repo, sha, path: self.raw if path == self.path else None)

    def url(self, path):
        return f"https://raw.githubusercontent.com/{self.repo}/{self.sha}/{path}"

    def fragment(self, first, last):
        return {"url": self.url(self.path), "start_line": first, "end_line": last,
                "text": "\n".join(f"{n}: {self.lines[n - 1]}" for n in range(first, last + 1))}

    def request(self, request="references(local_offset) in op.py"):
        return reference_requests({"repo": self.repo, "sources": self.sources},
                                  self.snapshot, {"next_check": request}, self.cache)

    def test_same_basename_and_visible_local_use_return_its_constructor(self):
        result = self.request()
        self.assertEqual(len(result), 1)
        selected = result[0]
        self.assertEqual(selected["path"], self.path)
        text = "\n".join(self.lines[selected["start"] - 1:
                                    selected["start"] - 1 + selected["max_lines"]])
        self.assertIn("local_offset = lane % width", text)
        self.assertNotIn("local_offset = 900", text)
        self.assertNotIn("local_offset = 901", text)
        self.assertEqual(selected["reference_scan"]["python_local_owner"], "subject")
        self.assertFalse(selected["reference_scan"]["complete"])
        self.cache.assert_called_once_with(self.repo, self.sha, self.path)

    def test_argument_and_local_requests_share_the_same_owned_window(self):
        result = self.request("references(local_offset) references(width) in op.py")
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["reference_scan"]["python_local_owner"], "subject")
        self.assertLessEqual(result[0]["max_lines"], 80)

    def test_ambiguous_hints_or_two_explicit_paths_do_not_read_a_cache(self):
        self.sources[1]["text"] = "1: local_offset"
        self.assertEqual(self.request(), [])
        self.sources[1]["text"] = "1: # unrelated source"
        self.assertEqual(self.request("references(local_offset) in pkg/op.py and other/op.py"), [])
        self.cache.assert_not_called()

    def test_drifted_blob_abstains_and_drifted_quote_retains_unscoped_search(self):
        for invalid in ("blob", "quote"):
            with self.subTest(invalid=invalid):
                self.snapshot["blobs"][self.path] = "b" * 40 if invalid == "blob" else self.blob
                self.sources[0]["text"] = (
                    "unverified local_offset quote" if invalid == "quote"
                    else self.fragment(self.use, self.use)["text"]
                )
                result = self.request("references(local_offset) in pkg/op.py")
                if invalid == "blob":
                    self.assertEqual(result, [])
                else:
                    self.assertTrue(result)
                    self.assertTrue(all("reference_scan" not in row for row in result))

    def test_conflicting_visible_owners_do_not_infer_one_binding(self):
        self.sources.append(self.fragment(3, 3))
        result = self.request()
        self.assertTrue(result)
        self.assertTrue(all("reference_scan" not in row for row in result))

    def test_globals_and_nested_scopes_keep_the_module_search(self):
        for scope in ("    global local_offset\n", "    def nested():\n        pass\n"):
            with self.subTest(scope=scope):
                raw = self.raw.replace("def subject(lane, width):\n", "def subject(lane, width):\n" + scope)
                lines = raw.splitlines()
                use = next(i for i, line in enumerate(lines, 1)
                           if line == "    return local_offset + width * 0")
                body = raw.encode()
                snapshot = {**self.snapshot, "blobs": {self.path: hashlib.sha1(
                    b"blob " + str(len(body)).encode() + b"\0" + body).hexdigest()}}
                source = {"url": self.url(self.path), "start_line": use, "end_line": use,
                          "text": f"{use}: {lines[use - 1]}"}
                result = reference_requests({"repo": self.repo, "sources": [source]},
                                            snapshot, {"next_check": "references(local_offset)"},
                                            lambda *args: raw)
                self.assertTrue(result)
                self.assertTrue(all("reference_scan" not in row for row in result))

    def test_qualified_terminal_hint_is_not_a_local_binding_claim(self):
        result = self.request("references(self.local_offset) in pkg/op.py")
        self.assertTrue(result)
        self.assertTrue(all("reference_scan" not in row for row in result))

    def test_signature_references_do_not_claim_the_body_argument_binding(self):
        for signature in ("local_offset=local_offset", "local_offset: local_offset",
                          "local_offset) -> local_offset"):
            with self.subTest(signature=signature):
                if ")" in signature:
                    declaration = "def subject(" + signature + ":"
                else:
                    declaration = "def subject(" + signature + "):"
                raw = "local_offset = 2\n" + declaration + "\n    return local_offset\n"
                body = raw.encode()
                snapshot = {**self.snapshot, "blobs": {self.path: hashlib.sha1(
                    b"blob " + str(len(body)).encode() + b"\0" + body).hexdigest()}}
                source = {"url": self.url(self.path), "start_line": 2, "end_line": 2,
                          "text": "2: " + declaration}
                result = reference_requests({"repo": self.repo, "sources": [source]},
                                            snapshot, {"next_check": "references(local_offset)"},
                                            lambda *args: raw)
                self.assertTrue(result)
                self.assertTrue(all("reference_scan" not in row for row in result))

    def test_fully_supplied_local_scope_does_not_trigger_an_extra_read(self):
        first = self.lines.index("def subject(lane, width):") + 1
        self.sources = [self.fragment(first, self.use)]
        self.assertEqual(self.request("references(local_offset) in pkg/op.py"), [])


if __name__ == "__main__":
    unittest.main()
