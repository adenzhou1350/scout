"""Offline public-context boundaries: no credentials, network, models or GPUs."""

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, quote, urlencode, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import kimi_scout_context as context

COMMIT = "a" * 40
TREE = "b" * 40
BLOB = "c" * 40
REPO = "owner/project"
API = f"https://api.github.com/repos/{REPO}"
RAW = f"https://raw.githubusercontent.com/{REPO}/{COMMIT}/src/kernel.py"


def git_blob(text):
    data = text.encode("utf-8")
    return hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()


class ContextTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.context = context.PublicContext(self.root, github_auth=True)
        self.calls = []
        self.metadata = {"private": False, "visibility": "public", "full_name": REPO}
        self.tree = {
            "tree": [
                {"path": "src/kernel.py", "type": "blob", "mode": "100644", "sha": BLOB}
            ],
            "truncated": False,
        }
        self.raw = "\n".join(f"value_{i} = {i}" for i in range(1, 301))
        self.routes = {
            API + f"/issues/{number}/timeline?per_page=50&page=1": []
            for number in (12, 13)
        }
        self.fetch = patch.object(context.scout, "fetch", side_effect=self.fake_fetch)
        self.fetch.start()
        self.addCleanup(self.fetch.stop)

    def fake_fetch(self, url, limit=1_000_000, github_auth=False):
        self.calls.append((url, limit, github_auth))
        if url == API:
            return json.dumps(self.metadata)
        if url in {API + "/commits/main", API + "/commits/" + COMMIT}:
            return json.dumps({"sha": COMMIT, "commit": {"tree": {"sha": TREE}}})
        if url == API + f"/git/trees/{TREE}?recursive=1":
            tree = []
            for row in self.tree["tree"]:
                source_url = f"https://raw.githubusercontent.com/{REPO}/{COMMIT}/" + quote(row["path"], safe="/")
                raw = self.raw if source_url == RAW else self.routes.get(source_url)
                tree.append({**row, "sha": git_blob(raw)} if isinstance(raw, str) else row)
            return json.dumps({**self.tree, "tree": tree})
        if url == RAW:
            return self.raw
        if url in self.routes:
            value = self.routes[url]
            return value if isinstance(value, str) else json.dumps(value)
        raise AssertionError(f"unexpected fetch: {url}")

    def issue_route(self, page=1, sort="updated"):
        return (
            API
            + f"/issues?state=open&sort={sort}&direction=desc&per_page=30&page={page}"
        )

    def test_oversized_immutable_commit_uses_compact_identity_without_larger_read_cap(self):
        original = self.context._json

        def metadata(url, limit=context.API_LIMIT, authenticated=True):
            if url == API + "/commits/" + COMMIT:
                raise ValueError("source exceeds read budget")
            if url == API + "/git/commits/" + COMMIT:
                self.assertEqual(limit, 300_000)
                return {"sha": COMMIT, "tree": {"sha": TREE}}
            return original(url, limit, authenticated)

        with patch.object(self.context, "_json", side_effect=metadata):
            result = self.context.snapshot(REPO, COMMIT)
        self.assertEqual(result["commit"], COMMIT)
        self.assertIn("src/kernel.py", result["files"])

    def test_compact_identity_must_match_requested_commit(self):
        def metadata(url, limit=context.API_LIMIT, authenticated=True):
            if url == API:
                return self.metadata
            if "/git/commits/" in url:
                return {"sha": "d" * 40, "tree": {"sha": TREE}}
            raise ValueError("source exceeds read budget")

        with patch.object(self.context, "_json", side_effect=metadata), self.assertRaisesRegex(
            ValueError, "resolved revision does not match"
        ):
            self.context.snapshot(REPO, COMMIT)

    def test_oversized_default_branch_resolves_through_bounded_commit_list(self):
        self.metadata["default_branch"] = "main"
        original = self.context._json

        def metadata(url, limit=context.API_LIMIT, authenticated=True):
            if url == API + "/commits/main":
                raise ValueError("source exceeds read budget")
            if url == API + "/commits?sha=main&per_page=1":
                self.assertEqual(limit, 300_000)
                return [{"sha": COMMIT, "commit": {"tree": {"sha": TREE}}}]
            return original(url, limit, authenticated)

        with patch.object(self.context, "_json", side_effect=metadata) as read:
            result = self.context.snapshot(REPO, "main")
            self.assertEqual(result["commit"], COMMIT)
            self.assertIn("src/kernel.py", result["files"])
            calls = read.call_count
            self.assertEqual(self.context.snapshot(REPO, COMMIT), result)
            self.assertEqual(read.call_count, calls)

    def test_symbolic_budget_and_transport_failures_do_not_trigger_compact_guess(self):
        for ref, default, failure in (
            ("main", None, ValueError("source exceeds read budget")),
            ("tag", "main", ValueError("source exceeds read budget")),
            ("main", "main", OSError("offline")),
            (COMMIT, "main", OSError("offline")),
        ):
            self.metadata["default_branch"] = default
            ctx = context.PublicContext(self.root, github_auth=True)
            original = ctx._json

            def metadata(url, limit=context.API_LIMIT, authenticated=True):
                if url == API:
                    return original(url, limit, authenticated)
                if "/git/commits/" in url or "/commits?" in url:
                    self.fail("unjustified compact fallback")
                raise failure

            with self.subTest(ref=ref, default=default), patch.object(ctx, "_json", side_effect=metadata):
                with self.assertRaises(type(failure)):
                    ctx.snapshot(REPO, ref)

    def test_private_metadata_blocks_context_even_with_configured_auth(self):
        self.metadata["private"] = True
        for operation in (
            lambda: self.context.snapshot(REPO),
            lambda: self.context.source(REPO, COMMIT, "src/kernel.py"),
            lambda: self.context.issue_page(REPO),
            lambda: self.context.issue_sources(REPO, 1),
            lambda: self.context.duplicate_sources(REPO, "candidate fix"),
        ):
            with self.assertRaisesRegex(ValueError, "non-public"):
                operation()
        self.assertTrue(all(url == API and auth is True for url, _, auth in self.calls))
        self.assertFalse(list((self.root / "public-cache").iterdir()))

    def test_rust_source_is_pinned_numbered_and_cached_without_execution(self):
        path = "rust/lancedb/src/table.rs"
        url = f"https://raw.githubusercontent.com/{REPO}/{COMMIT}/{path}"
        self.tree["tree"] = [
            {"path": path, "type": "blob", "mode": "100644", "sha": BLOB}
        ]
        self.routes[url] = "pub async fn count_rows() -> usize {\n    0\n}\n"
        first = self.context.source(REPO, COMMIT, path, start=1, max_lines=2)
        self.assertEqual(first["url"], url)
        self.assertEqual(first["text"], "1: pub async fn count_rows() -> usize {\n2:     0")
        self.assertEqual(first["total_lines"], 3)
        self.assertEqual(first["end_line"], 2)
        calls = list(self.calls)
        second = self.context.source(REPO, COMMIT, path, start=3, max_lines=1)
        self.assertEqual(second["text"], "3: }")
        self.assertEqual(self.calls, calls)
        self.assertIn((url, context.RAW_LIMIT, False), calls)

    def test_python_owner_companion_hint_selects_test_beyond_module_import(self):
        from kimi_scout_research import companion_source_hints

        path = "tests/test_core.py"
        url = f"https://raw.githubusercontent.com/{REPO}/{COMMIT}/{path}"
        self.tree["tree"].append({"path": path, "type": "blob", "mode": "100644", "sha": BLOB})
        self.routes[url] = "\n".join([
            "from pkg.core import Router", *["# setup context"] * 100,
            "def test_get_bounds():", "    assert Router()._get_bounds() == (0, 1)",
            *["# other context"] * 100,
        ])
        ordinary = self.context.source(REPO, COMMIT, path, hints="core", max_lines=70)
        self.assertEqual(ordinary["start_line"], 1)
        before = list(self.calls)
        hints = companion_source_hints({
            "url": RAW.replace("kernel.py", "core.py"),
            "python_definition_context": {"definitions": [
                {"qualified_name": "Router._get_bounds"},
            ]},
        }, "core")
        selected = self.context.source(REPO, COMMIT, path, hints=hints, max_lines=70)
        self.assertIn("def test_get_bounds():", selected["text"])
        self.assertGreater(selected["start_line"], 1)
        self.assertEqual(selected["end_line"] - selected["start_line"] + 1, 70)
        self.assertEqual(self.calls, before)

    def test_python_companion_without_matching_test_keeps_existing_fallback(self):
        from kimi_scout_research import companion_source_hints

        before = self.context.source(REPO, COMMIT, "src/kernel.py", hints="core", max_lines=70)
        hints = companion_source_hints({
            "url": RAW.replace("kernel.py", "core.py"),
            "python_definition_context": {"definitions": [
                {"qualified_name": "Router._uncovered"},
            ]},
        }, "core")
        after = self.context.source(REPO, COMMIT, "src/kernel.py", hints=hints, max_lines=70)
        self.assertEqual(before, after)

    def test_observed_channel_settings_reuse_public_metadata_without_fetch(self):
        self.metadata.update(
            has_pull_requests=True, pull_request_creation_policy="collaborators_only",
            permissions={"push": False},
        )
        self.context.snapshot(REPO)
        calls = list(self.calls)
        settings = self.context.observed_repository_settings(REPO)
        self.assertEqual(settings["pull_request_creation_policy"], "collaborators_only")
        self.assertTrue(settings["has_pull_requests"])
        self.assertFalse(settings["viewer_can_push"])
        settings["has_pull_requests"] = False
        self.assertTrue(self.context.observed_repository_settings(REPO)["has_pull_requests"])
        self.assertEqual(self.calls, calls)

    def test_unobserved_expired_or_private_settings_are_not_permissions(self):
        self.assertIsNone(self.context.observed_repository_settings(REPO))
        self.assertEqual(self.calls, [])
        with patch.object(context.time, "time", return_value=1000):
            self.context.snapshot(REPO)
        with patch.object(context.time, "time", return_value=1000 + context.PUBLIC_TTL):
            self.assertIsNone(self.context.observed_repository_settings(REPO))
            self.metadata["private"] = True
            with self.assertRaisesRegex(ValueError, "non-public"):
                self.context.snapshot(REPO)
            self.assertIsNone(self.context.observed_repository_settings(REPO))

    def test_visibility_must_be_explicitly_public_before_authenticated_context(self):
        for metadata in (
            {"private": False},
            {"private": False, "visibility": "internal"},
            {"visibility": "public"},
        ):
            self.metadata = metadata
            with self.assertRaisesRegex(ValueError, "non-public"):
                self.context.snapshot(REPO)
        self.assertTrue(all(url == API for url, _, _ in self.calls))

    def test_metadata_and_context_auth_remain_opt_in(self):
        unauthenticated = context.PublicContext(self.root)
        unauthenticated.source(REPO, COMMIT, "src/kernel.py")
        self.assertTrue(all(auth is False for _, _, auth in self.calls))

    def test_snapshot_is_bounded_and_skips_unsafe_paths_and_symlinks(self):
        for name in (
            "../escape",
            "/root",
            "a//b",
            "a/./b",
            "a\\b",
            "https://evil/x",
            "a\x00b",
        ):
            self.tree["tree"].append({"path": name, "type": "blob", "sha": BLOB})
        self.tree["tree"].append(
            {"path": "link", "type": "blob", "mode": "120000", "sha": BLOB}
        )
        self.tree["truncated"] = True
        snapshot = self.context.snapshot(REPO)
        self.assertEqual(snapshot["files"], ["src/kernel.py"])
        self.assertEqual(snapshot["blobs"], {"src/kernel.py": git_blob(self.raw)})
        self.assertEqual(snapshot["skipped_paths"], 8)
        self.assertTrue(snapshot["truncated"])
        self.assertLessEqual(
            sum(limit for _, limit, _ in self.calls),
            context.TREE_LIMIT + 2 * context.API_LIMIT,
        )
        self.assertEqual([auth for _, _, auth in self.calls], [True, True, True])

    def test_snapshot_cache_ttl_and_immutable_alias(self):
        with patch.object(context.time, "time", return_value=1000):
            first = self.context.snapshot(REPO)
            self.assertEqual(self.context.snapshot(REPO), first)
            self.assertEqual(self.context.snapshot(REPO, COMMIT), first)
        self.assertEqual(len(self.calls), 3)
        with patch.object(context.time, "time", return_value=1901):
            self.assertEqual(self.context.snapshot(REPO), first)
        self.assertEqual(len(self.calls), 6)
        with patch.object(context.time, "time", return_value=1902):
            self.assertEqual(self.context.snapshot(REPO, COMMIT), first)
        self.assertEqual(len(self.calls), 6)

    def test_scoped_tree_skips_large_unselected_subtrees_and_keeps_identity(self):
        subtree = "d" * 40
        top_url = API + f"/git/trees/{TREE}"
        sub_url = API + f"/git/trees/{subtree}?recursive=1"
        self.routes[top_url] = {
            "tree": [
                {"path": "src", "type": "tree", "mode": "040000", "sha": subtree},
                {"path": "vendor", "type": "tree", "mode": "040000", "sha": "e" * 40},
                {"path": "AGENTS.md", "type": "blob", "mode": "100644", "sha": BLOB},
            ]
        }
        self.routes[sub_url] = {
            "tree": [
                {"path": "kernel.py", "type": "blob", "mode": "100644", "sha": git_blob(self.raw)},
                {"path": "../escape.py", "type": "blob", "mode": "100644", "sha": BLOB},
            ]
        }
        scoped = context.PublicContext(self.root, True, {REPO: ["src"]})
        first = scoped.snapshot(REPO)
        self.assertEqual(first["files"], ["AGENTS.md", "src/kernel.py"])
        self.assertTrue(first["truncated"])
        self.assertEqual(first["tree_roots"], ["src"])
        self.assertEqual(scoped.snapshot(REPO, COMMIT), first)
        self.assertEqual(len(self.calls), 4)
        self.assertFalse(
            any(url.endswith(TREE + "?recursive=1") for url, _, _ in self.calls)
        )
        self.assertEqual(scoped.source(REPO, COMMIT, "src/kernel.py")["url"], RAW)
        # Unscoped cache does not alias a scoped snapshot.
        self.assertEqual(self.context.snapshot(REPO)["tree_roots"], [])

    def test_scoped_tree_rejects_unobserved_or_unsafe_roots(self):
        for roots in [["../src"], ["src/nested"], [], ["src"] * 9]:
            with self.assertRaises(ValueError):
                context.PublicContext(self.root, True, {REPO: roots})
        scoped = context.PublicContext(self.root, True, {REPO: ["src"]})
        self.routes[API + f"/git/trees/{TREE}"] = {"tree": []}
        with self.assertRaisesRegex(ValueError, "absent"):
            scoped.snapshot(REPO)
        self.routes[API + f"/git/trees/{TREE}"] = {"tree": [], "truncated": True}
        with self.assertRaisesRegex(ValueError, "truncated"):
            scoped.snapshot(REPO)

    def test_scoped_tree_recovers_truncated_listing_and_replaces_legacy_cache(self):
        subtree, nested = "d" * 40, "e" * 40
        trees = API + "/git/trees/"
        directory = {"path": "src", "type": "tree", "mode": "040000", "sha": subtree}
        child = {**directory, "path": "nested", "sha": nested}
        source = {"path": "kernel.py", "type": "blob", "mode": "100644", "sha": BLOB}
        self.routes.update({
            trees + TREE: {"tree": [directory]},
            trees + subtree + "?recursive=1": {"tree": [source], "truncated": True},
            trees + subtree: {"tree": [child]},
            trees + nested: {"tree": [source]},
        })
        scoped = context.PublicContext(self.root, True, {REPO: ["src"]})
        legacy_path = scoped._cache_path("snapshot", [REPO, COMMIT, ["src"]])
        legacy_path.write_text(json.dumps({"at": 0, "snapshot": {
            "repo": REPO, "commit": COMMIT, "files": ["src/kernel.py"],
            "blobs": {"src/kernel.py": BLOB}, "truncated": True, "tree_roots": ["src"],
        }}), encoding="utf-8")

        with patch.object(context, "TREE_RECOVERY_READS", 1):
            with self.assertRaisesRegex(ValueError, "exceeds recovery budget"):
                scoped.snapshot(REPO, COMMIT)
        self.assertFalse(json.loads(legacy_path.read_bytes())["snapshot"].get("scope_complete"))
        self.assertFalse(any(url == trees + nested for url, _, _ in self.calls))

        recovered = scoped.snapshot(REPO, COMMIT)
        self.assertEqual(recovered["blobs"], {"src/nested/kernel.py": BLOB})
        self.assertTrue(recovered["scope_complete"])
        self.assertTrue(recovered["truncated"])
        calls = len(self.calls)
        self.assertEqual(scoped.snapshot(REPO, COMMIT), recovered)
        self.assertEqual(len(self.calls), calls)

    def test_tree_metadata_stays_bounded(self):
        with patch.object(
            context.scout, "fetch", return_value="x" * (context.TREE_LIMIT + 1)
        ):
            with self.assertRaisesRegex(ValueError, "read budget"):
                self.context._read(API, context.TREE_LIMIT)

    def test_public_metadata_is_reused_for_fifteen_minutes(self):
        self.routes[self.issue_route()] = []
        with patch.object(context.time, "time", return_value=1000):
            self.context.issue_page(REPO)
        with patch.object(context.time, "time", return_value=1899):
            self.context.issue_page(REPO)
        self.assertEqual(sum(url == API for url, _, _ in self.calls), 1)
        with patch.object(context.time, "time", return_value=1900):
            self.context.issue_page(REPO)
        self.assertEqual(sum(url == API for url, _, _ in self.calls), 2)

    def test_new_context_rechecks_visibility_before_using_disk_cache(self):
        self.context.source(REPO, COMMIT, "src/kernel.py")
        self.metadata["private"] = True
        self.calls.clear()
        second = context.PublicContext(self.root, github_auth=True)
        with self.assertRaisesRegex(ValueError, "non-public"):
            second.source(REPO, COMMIT, "src/kernel.py")
        self.assertEqual(self.calls, [(API, context.API_LIMIT, True)])

    def test_raw_cache_survives_snapshot_expiry_and_visibility_is_rechecked(self):
        with patch.object(context.time, "time", return_value=1000):
            first = self.context.source(REPO, COMMIT, "src/kernel.py")
        with patch.object(context.time, "time", return_value=1901):
            second = context.PublicContext(self.root, github_auth=True)
            self.assertEqual(second.source(REPO, COMMIT, "src/kernel.py"), first)
        self.assertEqual(sum(url == RAW for url, _, _ in self.calls), 1)
        self.assertEqual(sum(url == API for url, _, _ in self.calls), 2)

    def test_input_paths_revisions_and_urls_fail_before_network(self):
        for path in (
            "../secret",
            "/secret",
            "a/../b",
            "a\\b",
            "a//b",
            "https://evil/x",
            "C:/file",
        ):
            with self.assertRaises(ValueError):
                self.context.source(REPO, COMMIT, path)
        for ref in ("../main", "/main", "main?x", "https://evil/x", "main#fragment"):
            with self.assertRaises(ValueError):
                self.context.snapshot(REPO, ref)
        for repo in ("../project", "owner/..", "https://evil/x", "owner/project?x"):
            with self.assertRaises(ValueError):
                self.context.snapshot(repo)
        self.assertEqual(self.calls, [])

    def test_nonexistent_path_and_mismatched_commit_never_fetch_raw(self):
        with self.assertRaisesRegex(ValueError, "absent"):
            self.context.source(REPO, COMMIT, "src/missing.py")
        self.assertFalse(
            any(url.startswith("https://raw.") for url, _, _ in self.calls)
        )
        other = "d" * 40
        self.routes[API + "/commits/" + other] = {"sha": COMMIT}
        with self.assertRaisesRegex(ValueError, "does not match"):
            self.context.source(REPO, other, "src/kernel.py")

    def test_relevant_window_is_numbered_citable_and_cached(self):
        first = self.context.source(REPO, COMMIT, "src/kernel.py", hints="value_240")
        self.assertEqual(first["url"], RAW)
        self.assertIn("240: value_240 = 240", first["text"])
        self.assertLessEqual(len(first["text"].splitlines()), 120)
        self.assertEqual(first["total_lines"], 300)
        self.assertTrue(first["truncated"])
        self.assertIn(
            "value_240 = 240", context.scout.normalized_excerpt(first["text"])
        )
        second = self.context.source(
            REPO, COMMIT, "src/kernel.py", start=250, max_lines=20
        )
        self.assertTrue(second["text"].startswith("250: value_250 = 250"))
        self.assertEqual((second["start_line"], second["end_line"]), (250, 269))
        self.assertEqual(sum(url == RAW for url, _, _ in self.calls), 1)
        self.assertFalse(next(auth for url, _, auth in self.calls if url == RAW))

    def test_definition_hint_fetches_masked_store_not_later_kernel_call(self):
        lines = [f"other_{i} = {i}" for i in range(1, 251)]
        lines[29] = "def grpo_fwd_kernel():"
        lines[94] = "    tl.store(loss_ptr + M, 0.0)"
        lines[189] = "grpo_fwd_kernel[(row_len,)]()"
        self.raw = "\n".join(lines)
        evidence = self.context.source(
            REPO, COMMIT, "src/kernel.py", hints="def grpo_fwd_kernel(", max_lines=100
        )
        self.assertIn("30: def grpo_fwd_kernel():", evidence["text"])
        self.assertIn("95:     tl.store(loss_ptr + M, 0.0)", evidence["text"])
        self.assertNotIn("190: grpo_fwd_kernel[(row_len,)]()", evidence["text"])

    def test_exact_literal_targets_registration_not_earlier_module_record(self):
        lines = self.raw.splitlines()
        lines[9] = '"pack_01234567": {"arch": "sm_103a"},'
        lines[229] = '"quant:k8192_bf16": "pack_01234567",'
        self.raw = "\n".join(lines)
        evidence = self.context.source(
            REPO,
            COMMIT,
            "src/kernel.py",
            hints="pack_01234567",
            exact_hint=': "pack_01234567"',
            max_lines=80,
        )
        self.assertIn('230: "quant:k8192_bf16"', evidence["text"])
        self.assertNotIn('10: "pack_01234567"', evidence["text"])
        self.assertTrue(evidence["exact_hint_matched"])
        self.assertTrue(evidence["truncated"])

    def test_missing_or_clipped_literal_is_not_reported_as_matched(self):
        evidence = self.context.source(
            REPO, COMMIT, "src/kernel.py", hints="value_200", exact_hint="MISSING"
        )
        self.assertIn("200: value_200", evidence["text"])
        self.assertFalse(evidence["exact_hint_matched"])
        self.raw = "x" * 9500 + "HIDDEN"
        fresh = context.PublicContext(self.root / "long-line")
        evidence = fresh.source(REPO, COMMIT, "src/kernel.py", exact_hint="HIDDEN")
        self.assertTrue(evidence["truncated"])
        self.assertFalse(evidence["exact_hint_matched"])

    def test_invalid_exact_literal_is_rejected_before_fetch(self):
        for value in ("", "x" * 513, "a\nb", "a\x00b", 3):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.context.source(REPO, COMMIT, "src/kernel.py", exact_hint=value)
        with self.assertRaises(ValueError):
            self.context.source(REPO, COMMIT, "src/kernel.py", exact_hint="x", start=1)
        self.assertEqual(self.calls, [])

    def test_python_qualified_method_hint_prefers_definition_over_header_mentions(self):
        lines = [f"other_{i} = {i}" for i in range(1, 301)]
        lines[0] = "# Mxfp4LinearMethod process_weights_after_loading guard missing?"
        lines[149] = "class Mxfp4LinearMethod(LinearMethodBase):"
        lines[199] = "    def process_weights_after_loading(self, layer):"
        lines[219] = "        if any(fn is None for fn in kernels):"
        lines[220] = "            raise RuntimeError('kernels unavailable')"
        self.raw = "\n".join(lines)
        evidence = self.context.source(
            REPO,
            COMMIT,
            "src/kernel.py",
            hints="Check Mxfp4LinearMethod.process_weights_after_loading for a guard",
        )
        self.assertIn("200:     def process_weights_after_loading", evidence["text"])
        self.assertIn("221:             raise RuntimeError", evidence["text"])
        self.assertNotIn("1: # Mxfp4LinearMethod", evidence["text"])

    def test_typescript_constant_hint_prefers_declaration_over_comment_mentions(self):
        lines = [f"// unrelated line {i}" for i in range(1, 301)]
        lines[0] = "// SAFE_NETWORK_CODES CHROMIUM_NETWORK_MESSAGE_RE classify retries"
        lines[189] = "export const SAFE_NETWORK_CODES = new Set(['ECONNRESET']);"
        lines[194] = "const CHROMIUM_NETWORK_MESSAGE_RE = /net::ERR_CONNECTION_RESET/;"
        self.raw = "\n".join(lines)
        evidence = self.context.source(
            REPO,
            COMMIT,
            "src/kernel.py",
            hints="Inspect SAFE_NETWORK_CODES and CHROMIUM_NETWORK_MESSAGE_RE retry handling",
        )
        self.assertIn("190: export const SAFE_NETWORK_CODES", evidence["text"])
        self.assertIn("195: const CHROMIUM_NETWORK_MESSAGE_RE", evidence["text"])
        self.assertNotIn("1: // SAFE_NETWORK_CODES", evidence["text"])

    def test_exact_hint_and_explicit_start_override_named_definition(self):
        lines = [f"other_{i} = {i}" for i in range(1, 301)]
        lines[39] = "async def target_method():"
        lines[199] = "# requested explicit anchor"
        self.raw = "\n".join(lines)
        explicit = self.context.source(
            REPO,
            COMMIT,
            "src/kernel.py",
            hints="target_method",
            start=200,
            max_lines=20,
        )
        self.assertEqual(explicit["start_line"], 200)
        literal = self.context.source(
            REPO,
            COMMIT,
            "src/kernel.py",
            hints="target_method",
            exact_hint="requested explicit anchor",
            max_lines=20,
        )
        self.assertIn("200: # requested explicit anchor", literal["text"])
        self.assertNotIn("40: async def target_method", literal["text"])

    def test_unmatched_or_empty_definition_hint_keeps_keyword_fallback(self):
        for hints in ("value_240", ""):
            with self.subTest(hints=hints):
                ordinary = self.context.source(
                    REPO, COMMIT, "src/kernel.py", hints=hints
                )
                with patch.object(context, "_definition_line", return_value=None):
                    fallback = self.context.source(
                        REPO, COMMIT, "src/kernel.py", hints=hints
                    )
                self.assertEqual(ordinary, fallback)

    def test_source_window_bounds_and_truncation_are_explicit(self):
        for kwargs in (
            {"start": 0},
            {"start": True},
            {"max_lines": 161},
            {"max_lines": 0},
        ):
            with self.assertRaises(ValueError):
                self.context.source(REPO, COMMIT, "src/kernel.py", **kwargs)
        self.assertEqual(self.calls, [])
        with self.assertRaisesRegex(ValueError, "beyond end"):
            self.context.source(REPO, COMMIT, "src/kernel.py", start=301)
        self.raw = "x" * 9500
        fresh = context.PublicContext(self.root / "fresh")
        evidence = fresh.source(REPO, COMMIT, "src/kernel.py")
        self.assertEqual(len(evidence["text"]), 9000)
        self.assertTrue(evidence["truncated"])
        self.assertEqual(evidence["end_line"], 1)

    def test_member_path_punctuation_is_quoted_in_immutable_raw_url(self):
        path = "src/file ?#%.py"
        self.tree["tree"].append({"path": path, "type": "blob", "sha": BLOB})
        url = (
            f"https://raw.githubusercontent.com/{REPO}/{COMMIT}/src/file%20%3F%23%25.py"
        )
        self.routes[url] = "print('public data only')\n"
        source = self.context.source(REPO, COMMIT, path)
        self.assertEqual(source["url"], url)
        self.assertEqual(source["text"], "1: print('public data only')")
        self.assertFalse(source["truncated"])
        self.assertEqual(source["end_line"], 1)

    def test_oversized_mock_response_is_rejected(self):
        self.raw = "x" * (context.RAW_LIMIT + 1)
        with self.assertRaisesRegex(ValueError, "read budget"):
            self.context.source(REPO, COMMIT, "src/kernel.py")
        self.assertFalse(list((self.root / "public-cache").glob("raw-*")))

    def test_issue_page_excludes_prs_and_never_uses_returned_urls(self):
        self.routes[self.issue_route(2)] = [
            {
                "number": 12,
                "title": "bug",
                "body": "details",
                "labels": [
                    {"name": "clawsweeper:no-new-fix-pr"},
                    {"name": 9},
                    "untrusted label shape",
                ],
                "html_url": "https://evil/x",
                "comments_url": "https://evil/comments",
            },
            {"number": 13, "title": "PR", "pull_request": {}},
            {"number": 14, "title": "closed", "state": "closed"},
        ]
        items = self.context.issue_page(REPO, 2)
        self.assertEqual([item["number"] for item in items], [12])
        self.assertEqual(items[0]["html_url"], f"https://github.com/{REPO}/issues/12")
        self.assertEqual(items[0]["labels"], ["clawsweeper:no-new-fix-pr"])
        self.assertEqual(len(self.calls), 2)
        with self.assertRaises(ValueError):
            self.context.issue_page(REPO, "https://evil")

    def test_issue_search_avoids_pr_flood_with_the_same_page_size(self):
        for page in range(1, 11):
            self.routes[self.issue_route(page)] = [
                {"number": page * 30 + n, "pull_request": {}}
                for n in range(30)
            ]
        query = urlencode({"q": f"repo:{REPO} is:issue is:open", "sort": "updated",
                           "order": "desc", "per_page": 30, "page": 1})
        route = "https://api.github.com/search/issues?" + query
        self.routes[route] = {"incomplete_results": False, "items": [
            {"number": 46268, "title": "[Bug]: NVFP4 memory allocation",
             "updated_at": "2026-11-15T08:49:23Z", "html_url": "https://evil/x"},
            {"number": 9, "pull_request": {}},
        ]}
        result = self.context.issue_page(REPO, search_issues=True)
        self.assertEqual([x["number"] for x in result], [46268])
        self.assertEqual(result[0]["html_url"], f"https://github.com/{REPO}/issues/46268")
        self.assertFalse(result.exhausted)
        self.assertEqual([x[0] for x in self.calls], [API, route])

    def test_incomplete_issue_search_is_not_an_empty_completed_scan(self):
        route = "https://api.github.com/search/issues?" + urlencode({
            "q": f"repo:{REPO} is:issue is:open", "sort": "created",
            "order": "desc", "per_page": 30, "page": 2,
        })
        for response in ({"incomplete_results": True, "items": []},
                         {"items": []}, [], {"incomplete_results": False, "items": {}}):
            self.routes[route] = response
            with self.subTest(response=response), self.assertRaises(ValueError):
                self.context.issue_page(REPO, 2, sort="created", search_issues=True)
        self.routes[route] = {"incomplete_results": False, "items": []}
        self.assertTrue(self.context.issue_page(REPO, 2, sort="created", search_issues=True).exhausted)

    def test_issue_search_does_not_silently_drop_literal_label_constraints(self):
        for options in ({"search_issues": "yes"}, {"search_issues": True, "labels": ["bug"]},
                        {"search_issues": True, "page": 11}):
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, "issue-only search"):
                self.context.issue_page(REPO, **options)
        self.assertEqual(self.calls, [])

    def test_issue_search_time_boundary_is_literal_inclusive_and_bounded(self):
        query = urlencode({
            "q": f"repo:{REPO} is:issue is:open updated:<=2026-11-12T03:11:36+00:00",
            "sort": "updated", "order": "desc", "per_page": 30, "page": 1,
        })
        route = "https://api.github.com/search/issues?" + query
        self.routes[route] = {"incomplete_results": False, "items": [{"number": 12}]}
        rows = self.context.issue_page(
            REPO, search_issues=True, updated_before="2026-11-12T03:11:36Z",
        )
        self.assertEqual([row["number"] for row in rows], [12])
        self.assertEqual(self.calls[-1][0], route)

    def test_issue_time_boundary_rejects_invalid_or_unordered_queries_before_fetch(self):
        options = [
            {"updated_before": "2026-11-12T03:11:36Z"},
            {"search_issues": True, "sort": "created", "updated_before": "2026-11-12T03:11:36Z"},
        ]
        options.extend({"search_issues": True, "updated_before": value}
                       for value in (True, "2026-02-30T00:00:00Z", "2026-11-12", "x repo:other/repo", "2026-11-12T03:11:36+00:00"))
        for item in options:
            with self.subTest(options=item), self.assertRaises(ValueError):
                self.context.issue_page(REPO, **item)
        self.assertEqual(self.calls, [])

    def test_created_issue_order_is_opt_in_and_does_not_change_default(self):
        self.routes[self.issue_route()] = [{"number": 12}]
        self.routes[self.issue_route(sort="created")] = [
            {"number": 13, "pull_request": {}}, {"number": 14},
            {"number": 15, "state": "closed"},
        ]
        self.assertEqual([i["number"] for i in self.context.issue_page(REPO)], [12])
        created = self.context.issue_page(REPO, sort="created")
        self.assertEqual([i["number"] for i in created], [14])
        self.assertFalse(created.exhausted)
        self.assertEqual(self.context.issue_page(REPO, sort="updated")[0]["number"], 12)
        self.assertEqual(self.context.issue_page(REPO, sort="created")[0]["number"], 14)
        self.assertEqual([call[0] for call in self.calls], [
            API, self.issue_route(), self.issue_route(sort="created"),
            self.issue_route(), self.issue_route(sort="created"),
        ])
        self.routes[self.issue_route(2, "created")] = []
        self.assertTrue(self.context.issue_page(REPO, 2, sort="created").exhausted)

    def test_invalid_issue_order_is_rejected_before_any_fetch(self):
        for value in (None, True, 1, [], {}, "comments", "CREATED", "created&state=all"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "issue sort"):
                self.context.issue_page(REPO, sort=value)
        self.assertEqual(self.calls, [])

    def test_required_labels_are_one_encoded_intersection_with_existing_pagination(self):
        route = self.issue_route(page=3, sort="created") + "&labels=bug%2Cneeds+triage%26review"
        self.routes[route] = [
            {"number": 7, "title": "reported bug", "body": "details",
             "labels": [{"name": "bug"}, {"name": "needs triage&review"}]},
            {"number": 8, "pull_request": {}, "title": "fix"},
        ]
        page = self.context.issue_page(REPO, 3, sort="created", labels=["bug", "needs triage&review"])
        self.assertEqual([item["number"] for item in page], [7])
        self.assertFalse(page.exhausted)
        self.assertEqual([url for url, _, _ in self.calls], [API, route])
        self.assertEqual(parse_qs(urlsplit(route).query)["labels"], ["bug,needs triage&review"])

    def test_invalid_literal_labels_fail_before_fetch(self):
        for labels in (None, "bug", ["a,b"], ["bug", "bug"], [""], [" bug"], [None]):
            with self.subTest(labels=labels), self.assertRaisesRegex(ValueError, "issue labels"):
                self.context.issue_page(REPO, labels=labels)
        self.assertEqual(self.calls, [])

    def test_pr_only_issue_page_does_not_exhaust_later_issues(self):
        self.routes[self.issue_route(1)] = [
            {"number": number, "title": "PR", "pull_request": {}}
            for number in range(1, 31)
        ]
        self.routes[self.issue_route(2)] = [
            {"number": 31, "title": "real issue", "body": "details"}
        ]
        self.routes[self.issue_route(3)] = []

        first = self.context.issue_page(REPO, 1)
        self.assertIsInstance(first, list)
        self.assertEqual(first, [])
        self.assertFalse(first.exhausted)
        second = self.context.issue_page(REPO, 2)
        self.assertEqual([item["number"] for item in second], [31])
        self.assertFalse(second.exhausted)
        last = self.context.issue_page(REPO, 3)
        self.assertEqual(last, [])
        self.assertTrue(last.exhausted)

    def test_short_filtered_issue_page_is_not_raw_exhaustion(self):
        self.routes[self.issue_route()] = [
            {"number": 1, "title": "PR", "pull_request": {}},
            {"number": 2, "title": "closed", "state": "closed"},
        ]
        page = self.context.issue_page(REPO)
        self.assertEqual(page, [])
        self.assertFalse(page.exhausted)
        self.assertEqual(json.loads(json.dumps(page)), [])

    def test_issue_evidence_bounds_full_issue_and_three_comments(self):
        self.routes[API + "/issues/12"] = {
            "number": 12,
            "title": "bug",
            "body": "b" * 6000,
            "updated_at": "2026-10-24T01:02:03Z",
            "comments": 5,
            "user": {"login": "issue-author"},
            "comments_url": "https://evil/comments",
            "html_url": "https://evil/x",
        }
        self.routes[API + "/issues/12/comments?per_page=3&page=2"] = [
            {"id": i, "body": "c" * 1500 + "\nUpdate: standalone replay passed; no root cause established.", "html_url": "https://evil/x",
             "user": {"login": "comment-author"}}
            for i in range(1, 5)
        ]
        sources = self.context.issue_sources(REPO, 12)
        self.assertEqual(
            [len(item["text"]) for item in sources], [5000, 1200, 1200, 1200]
        )
        self.assertTrue(all(item["truncated"] for item in sources))
        self.assertTrue(sources[0]["comments_truncated"])
        self.assertEqual(sources[0]["observed_report_updated_at"], "2026-10-24T01:02:03Z")
        self.assertTrue(sources[-1]["url"].endswith("/issues/12#issuecomment-3"))
        self.assertEqual([s.get('observed_author_login') for s in sources],
                         ['issue-author', 'comment-author', 'comment-author', 'comment-author'])
        self.assertTrue(all("evil" not in url for url, _, _ in self.calls))
        self.assertTrue(all("Update: standalone replay passed; no root cause established." in s["text"] for s in sources[1:]))

    def test_issue_sample_reads_later_decision_without_an_extra_get(self):
        self.routes[API + "/issues/12"] = {
            "number": 12, "title": "reported defect", "body": "report",
            "comments": 9,
        }
        route = API + "/issues/12/comments?per_page=3&page=3"
        self.routes[route] = [
            {"id": 7, "body": "This use is unsupported."},
            {"id": 8, "body": "I am implementing the documentation change."},
            {"id": 9, "body": "Please keep it scoped to model documentation."},
        ]
        sources = self.context.issue_sources(REPO, 12)
        self.assertIn("unsupported", sources[1]["text"])
        self.assertIn("implementing", sources[2]["text"])
        self.assertEqual(sources[0]["comments_page"], 3)
        self.assertTrue(sources[0]["comments_truncated"])
        self.assertEqual(
            sum("/comments?" in url for url, _, _ in self.calls), 1
        )
        self.assertIn((route, 300_000, True), self.calls)
        self.assertEqual(len(sources), 4)
        self.assertEqual([s["text"] for s in sources[1:]], [c["body"] for c in self.routes[route]])

    def test_issue_partial_last_page_does_not_repair_or_retry_the_sample(self):
        self.routes[API + "/issues/12"] = {
            "number": 12, "title": "report", "body": "", "comments": 7,
        }
        self.routes[API + "/issues/12/comments?per_page=3&page=3"] = [
            {"id": 7, "body": "Latest observed ownership."},
        ]
        sources = self.context.issue_sources(REPO, 12)
        self.assertEqual(len(sources), 2)
        self.assertTrue(sources[0]["comments_truncated"])
        self.assertEqual(sum("/comments?" in u for u, _, _ in self.calls), 1)

    def test_issue_zero_or_unknown_comment_counts_stay_explicit(self):
        self.routes[API + "/issues/12"] = {
            "number": 12, "title": "report", "body": "", "comments": 0,
        }
        sources = self.context.issue_sources(REPO, 12)
        self.assertFalse(sources[0]["comments_truncated"])
        self.assertFalse(any("/comments?" in u for u, _, _ in self.calls))
        self.routes[API + "/issues/13"] = {
            "number": 13, "title": "report", "body": "", "comments": True,
        }
        self.routes[API + "/issues/13/comments?per_page=3&page=1"] = []
        sources = self.context.issue_sources(REPO, 13)
        self.assertTrue(sources[0]["comments_truncated"])
        self.assertEqual(sources[0]["comments_page"], 1)

    def test_duplicate_search_uses_relevance_not_recent_activity(self):
        queries = []
        original = self.fake_fetch

        def search_fetch(url, limit=1_000_000, github_auth=False):
            if not url.startswith("https://api.github.com/search/issues?"):
                return original(url, limit, github_auth)
            query = parse_qs(urlsplit(url).query)
            queries.append(query)
            # A busy PR can be recent without covering this failure mechanism.
            unrelated = [{"number": n, "title": "Recent unrelated parser update",
                          "body": "CI activity", "pull_request": {}} for n in range(1, 6)]
            duplicate = {"number": 99, "title": "Respect quoted brackets in streaming",
                         "body": "The quoted closing bracket truncates the tool call.",
                         "pull_request": {}}
            return json.dumps({"items": unrelated if query.get("sort") == ["updated"]
                               else [duplicate, *unrelated[:4]]})

        with patch.object(context.scout, "fetch", side_effect=search_fetch):
            sources = self.context.duplicate_sources(REPO, "pythonic")
        self.assertEqual(len(queries), 1)
        self.assertNotIn("sort", queries[0])
        self.assertEqual(queries[0]["per_page"], ["5"])
        self.assertEqual(len(sources), 5)
        self.assertTrue(sources[0]["url"].endswith("/pull/99"))
        self.assertIn("quoted closing bracket", sources[0]["text"])
        self.assertFalse(sources[0]["search_exhaustive"])

    def test_duplicate_query_cannot_escape_repo_or_claim_exhaustive_search(self):
        title = 'fix repo:secret/data OR https://evil.example "' + "x" * 1000
        self.routes = {}
        original = self.fake_fetch

        def search_fetch(url, limit=1_000_000, github_auth=False):
            if url.startswith("https://api.github.com/search/issues?"):
                self.calls.append((url, limit, github_auth))
                return json.dumps(
                    {
                        "items": [
                            {
                                "number": i,
                                "title": "existing fix",
                                "body": "details",
                                "pull_request": {},
                                "html_url": "https://evil/x",
                            }
                            for i in range(1, 8)
                        ],
                        "incomplete_results": False,
                    }
                )
            return original(url, limit, github_auth)

        with patch.object(context.scout, "fetch", side_effect=search_fetch):
            sources = self.context.duplicate_sources(REPO, title)
        self.assertEqual(len(sources), 5)
        self.assertTrue(all(item["search_exhaustive"] is False for item in sources))
        self.assertTrue(
            all(
                item["url"].startswith(f"https://github.com/{REPO}/pull/")
                for item in sources
            )
        )
        query = parse_qs(urlsplit(self.calls[-1][0]).query)
        self.assertEqual(query["per_page"], ["5"])
        self.assertTrue(query["q"][0].startswith(f"repo:{REPO} in:title,body "))
        self.assertNotIn("repo:secret", query["q"][0])
        self.assertLess(len(query["q"][0]), 500)


    def duplicate_search(self, title, responses):
        queries = []
        original = self.fake_fetch

        def search_fetch(url, limit=1_000_000, github_auth=False):
            if url.startswith("https://api.github.com/search/issues?"):
                query = parse_qs(urlsplit(url).query)
                queries.append(query)
                return json.dumps({"items": responses[len(queries) - 1]})
            return original(url, limit, github_auth)

        with patch.object(context.scout, "fetch", side_effect=search_fetch):
            sources = self.context.duplicate_sources(REPO, title)
        self.assertTrue(all(q["per_page"] == ["5"] for q in queries))
        self.assertLessEqual(len(queries), 2)
        self.assertLessEqual(len(sources), 5)
        return sources, [q["q"][0] for q in queries]

    def test_qualified_method_hint_keeps_owner_in_both_bounded_queries(self):
        sources, queries = self.duplicate_search("OneToOne.update", [[], []])
        self.assertEqual(sources, [])
        self.assertEqual(queries, [
            f'repo:{REPO} in:title,body "OneToOne" "update"',
            f'repo:{REPO} in:title,body ("OneToOne" OR "One To One")',
        ])

    def test_missing_method_title_keeps_the_method_in_related_work_fallback(self):
        title = ("[Bug]: Built-in LMCacheConnectorV1 does not forward shutdown(), "
                 "so LMCache never stops and EngineCore is force-killed")
        report = {"number": 62808, "title": title, "body": "Current report"}
        historical = {"number": 36905, "title": "Add missing shutdown() to LMCacheConnectorV1",
                      "body": "Earlier unmerged work", "state": "closed", "pull_request": {}}
        sources, queries = self.duplicate_search(title, [[report], [historical]])
        self.assertEqual(queries[1],
                         f'repo:{REPO} is:pr in:title,body "LMCacheConnectorV1" "shutdown"')
        self.assertEqual(sources[0]["url"], f"https://github.com/{REPO}/pull/36905")
        self.assertEqual(sources[0]["observed_report_state"], "closed")
        self.assertFalse(sources[0]["search_exhaustive"])
        self.assertNotIn("merged", sources[0])

    def test_explicit_call_fallback_abstains_on_ambiguous_or_qualified_calls(self):
        for title in ("SomeWrapper open() and close()", "SomeWrapper.close()",
                      "SomeWrapper close(argument)", "shutdown() failure"):
            with self.subTest(title=title):
                _, queries = self.duplicate_search(title, [[], []])
                self.assertNotIn('"SomeWrapper" "close"', queries[-1])
                self.assertNotIn('"SomeWrapper" "open"', queries[-1])

    def test_explicit_call_terms_cannot_add_a_query_operator(self):
        _, queries = self.duplicate_search(
            'SomeWrapper shutdown() repo:secret/data OR is:open', [[], []])
        self.assertEqual(queries[-1], f'repo:{REPO} in:title,body ("SomeWrapper" OR "Some Wrapper") "shutdown"')
        self.assertNotIn('repo:secret', queries[-1])
        self.assertNotIn('is:open', queries[-1])

    def test_duplicate_search_retains_closed_report_state_without_rejecting_it(self):
        report = {
            "number": 4274, "title": "Nested blob bytes", "body": "Exact repro",
            "state": "closed", "state_reason": "completed",
        }
        with patch.object(context.time, "time", return_value=1234.5):
            sources, queries = self.duplicate_search("_rebuild_struct", [[report], []])
        self.assertEqual(len(queries), 2)
        self.assertEqual(len(sources), 1)
        self.assertEqual(sources[0]["observed_report_kind"], "issue")
        self.assertEqual(sources[0]["observed_report_state"], "closed")
        self.assertEqual(sources[0]["observed_report_state_reason"], "completed")
        self.assertEqual(sources[0]["lifecycle_observed_at"], 1234.5)
        self.assertIn("does not prove", sources[0]["lifecycle_scope"])
        self.assertIn("Exact repro", sources[0]["text"])

    def test_duplicate_search_distinguishes_closed_pr_from_merged(self):
        pull = {
            "number": 4305, "title": "Nested blob repair", "body": "Proposed fix",
            "state": "closed", "state_reason": "completed", "pull_request": {},
        }
        sources, queries = self.duplicate_search("_rebuild_struct", [[pull]])
        self.assertEqual(len(queries), 1)
        self.assertEqual(sources[0]["observed_report_kind"], "pull_request")
        self.assertEqual(sources[0]["observed_report_state"], "closed")
        self.assertIsNone(sources[0]["observed_report_state_reason"])
        self.assertNotIn("merged", sources[0])

    def test_duplicate_search_missing_or_malformed_state_is_not_invented(self):
        for state in (None, "merged", True, {"state": "closed"}):
            with self.subTest(state=state):
                pull = {
                    "number": 3, "title": "Potential repair", "body": "details",
                    "state": state, "state_reason": "completed", "pull_request": {},
                }
                sources, _ = self.duplicate_search("factory", [[pull]])
                self.assertEqual(len(sources), 1)
                self.assertEqual(sources[0]["observed_report_state"], "unknown")
                self.assertIsNone(sources[0]["observed_report_state_reason"])

    def test_duplicate_search_open_report_unknown_reason_stays_unknown(self):
        report = {
            "number": 4, "title": "Open report", "body": "details",
            "state": "open", "state_reason": "some new API reason",
        }
        sources, _ = self.duplicate_search("factory", [[report], []])
        self.assertEqual(sources[0]["observed_report_state"], "open")
        self.assertIsNone(sources[0]["observed_report_state_reason"])

    def test_duplicate_fallback_preserves_title_modes(self):
        cases = (
            ("多物品分类打分(MIS融合)路径忽略temperature", '"MIS" "temperature"'),
            ("fix a score temperature bug", '"fix" "a"'),
            ("修复 温度 评分 路径", '"修复" "温度"'),
            ("修复 MIS 中 _multi_position_score_rows 温度", '"_multi_position_score_rows"'),
        )
        for title, fallback in cases:
            with self.subTest(title=title):
                sources, queries = self.duplicate_search(title, [[], []])
                self.assertEqual(sources, [])
                self.assertEqual(len(queries), 2)
                self.assertEqual(queries[-1], f"repo:{REPO} in:title,body {fallback}")

    def test_mixed_title_can_retrieve_differently_worded_fix(self):
        title = "JIT object 命名仅用源文件 basename，同名源文件产物互相覆盖"
        pr = {"number": 3, "title": "fix(jit): unify object naming", "pull_request": {}}
        sources, queries = self.duplicate_search(title, [[], [pr]])
        self.assertEqual(queries[-1], f'repo:{REPO} in:title,body "JIT" "object"')
        self.assertEqual(sources[0]["url"], f"https://github.com/{REPO}/pull/3")
        self.assertEqual(sources[0]["search_query"], queries[-1])
        self.assertFalse(sources[0]["search_exhaustive"])

    def test_duplicate_issue_only_sample_retains_report_and_searches_prs(self):
        issue = {"number": 1, "title": "flag_name report"}
        pr = {"number": 2, "title": "existing fix", "pull_request": {}}
        sources, queries = self.duplicate_search(issue["title"], [[issue], [pr]])
        self.assertEqual(queries[-1], f'repo:{REPO} is:pr in:title,body "flag_name"')
        self.assertEqual([s["is_pr"] for s in sources], [True, False])
        self.assertEqual(sources[1]["search_query"], queries[0])

    def test_duplicate_pr_hit_stops_and_identical_empty_query_is_not_repeated(self):
        pr = {"number": 2, "title": "existing fix", "pull_request": {}}
        sources, queries = self.duplicate_search("flag_name report", [[pr]])
        self.assertEqual(len(queries), 1)
        self.assertEqual(len(sources), 1)
        sources, queries = self.duplicate_search("flag_name", [[]])
        self.assertEqual(sources, [])
        self.assertEqual(len(queries), 1)

    def test_duplicate_pr_fallback_filters_foreign_issue_and_repeated_hits(self):
        issue = {"number": 1, "title": "report"}
        pr = {"number": 2, "title": "existing fix", "pull_request": {}}
        foreign = dict(pr, repository_url="https://api.github.com/repos/other/repo")
        sources, queries = self.duplicate_search(
            "flag_name report", [[issue], [foreign, issue, pr, pr]]
        )
        self.assertEqual(len(queries), 2)
        self.assertEqual([s["url"].rsplit("/", 1)[-1] for s in sources], ["2", "1"])
        sources, queries = self.duplicate_search("flag_name report", [[foreign], []])
        self.assertEqual(sources, [])
        self.assertEqual(len(queries), 2)


if __name__ == "__main__":
    unittest.main()
