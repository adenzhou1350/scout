"""Check the small public library's editing and retrieval boundaries."""

import contextlib
import copy
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import knowledge_notes as notes  # noqa: E402


class KnowledgeNotesTests(unittest.TestCase):
    def test_mxfp8_config_advice_matches_the_observed_source_window(self):
        from scout_lesson_context import lesson_suggestions, source_window_url

        url = (
            "https://raw.githubusercontent.com/vllm-project/vllm/"
            "083fbac021348c2c7af8a7bc71ba18199d0dd7a4/"
            "vllm/model_executor/layers/fused_moe/config.py"
        )
        unrelated = source_window_url({"url": url, "start_line": 841, "end_line": 884})
        constructor = source_window_url({"url": url, "start_line": 721, "end_line": 840})
        query = "Inspect the selected quantization configuration window."
        target = "mxfp8-scales-are-generated-per-input"
        self.assertNotIn(target, [c["id"] for c in lesson_suggestions(
            query, source_urls=[unrelated, unrelated],
        )["matches"]])
        self.assertEqual([target], [c["id"] for c in lesson_suggestions(
            query, source_urls=[unrelated, constructor],
        )["matches"]])

    def test_bf16_source_advice_includes_deferred_native_asset_preflight(self):
        from scout_lesson_context import lesson_suggestions

        for path in (
            "vllm/model_executor/layers/fused_moe/experts/trtllm_bf16_moe.py",
            "tests/kernels/moe/test_trtllm_bf16_moe.py",
        ):
            result = lesson_suggestions("native BF16 MoE validation", source_urls=[
                "https://raw.githubusercontent.com/vllm-project/vllm/"
                "0f6b26191064384aa35060c87f4ed570c7875e66/" + path])
            card = next(c for c in result["matches"]
                        if c["id"] == "native-jit-preflight-after-wheel-resolution")
            self.assertIn("artifact lookup", card["lesson"])
            self.assertIn("CPU import is not proof", str(card["evidence"]))
            self.assertTrue(result["source_path_match"])
            self.assertLessEqual(len(json.dumps(card).encode()), 8192)

    def test_marlin_advice_preserves_checkpoint_to_runtime_conversion(self):
        from scout_lesson_context import lesson_suggestions

        result = lesson_suggestions("Marlin activation_key support predicate", source_urls=[
            "https://raw.githubusercontent.com/vllm-project/vllm/"
            "0f6b26191064384aa35060c87f4ed570c7875e66/"
            "vllm/model_executor/layers/fused_moe/experts/marlin_moe.py"])
        card = next(c for c in result["matches"]
                    if c["id"] == "checkpoint-keys-versus-backend-runtime-quantization")
        self.assertEqual(card["status"], "counterexample")
        self.assertIn("fp8_w8a16_moe_quant_config", card["lesson"])
        self.assertIn("Do not add activation_key is None blindly", card["lesson"])
        self.assertIn("not every possible combination", card["avoid_when"])
        self.assertTrue(result["source_path_match"])
        self.assertLessEqual(len(json.dumps(card).encode()), 8192)
        self.assertNotIn("qualified", result)

    def test_source_advice_keeps_runtime_and_negotiated_geometry_boundaries(self):
        from scout_lesson_context import lesson_suggestions

        for path in (
            "vllm/v1/attention/backends/mla/indexer.py",
            "requirements/cuda.txt",
        ):
            with self.subTest(path=path):
                result = lesson_suggestions("current source native validation", source_urls=[
                    "https://raw.githubusercontent.com/vllm-project/vllm/"
                    "a7407ab44557802ca32a0ba2c2707362d7d21563/" + path])
                card = next(c for c in result["matches"]
                            if c["id"] == "reuse-hardware-evidence-by-scope")
                self.assertTrue(result["source_path_match"])
                self.assertEqual(result["oversized_matches_omitted"], 0)
                self.assertLessEqual(len(json.dumps(card).encode()), 8192)
                evidence = " ".join(row["note"] for row in card["evidence"])
                self.assertIn("declares64 uncompressed", evidence)
                self.assertIn("2.14.0", evidence)
                self.assertIn("external,not our measurement", evidence)
                self.assertIn("old release witness current-main qualification", evidence)
                self.assertNotIn("qualified", result)

    def test_effective_env_default_advice_retains_raw_and_native_boundaries(self):
        from scout_lesson_context import lesson_suggestions

        result = lesson_suggestions("VLLM_USE_DEEP_GEMM_E8M0 hf_overrides effective environment default", source_urls=[
            "https://raw.githubusercontent.com/vllm-project/vllm/"
            "6ee316eaeac39d315837e87f981a7b0f18f7b010/vllm/envs.py"])
        card = next(c for c in result["matches"] if c["id"] == "environment-presence-versus-effective-default")
        self.assertEqual(card["status"], "counterexample")
        self.assertIn("an absent variable still reads true", card["lesson"])
        self.assertIn("do not execute DeepGEMM", card["avoid_when"])
        self.assertTrue(any("preserve explicit '0'" in e["note"] for e in card["evidence"]))
        self.assertTrue(result["source_path_match"])
        self.assertLessEqual(len(json.dumps(card).encode()), 8192)
        self.assertNotIn("qualified", result)

    def test_config_override_countercontrol_is_reusable_without_a_bug_claim(self):
        from scout_lesson_context import lesson_suggestions

        result = lesson_suggestions("hf_overrides kwargs pop get_config caller contract", source_urls=[
            "https://raw.githubusercontent.com/vllm-project/vllm/"
            "390836a3936629475696a2416378cf2f2aee8827/vllm/transformers_utils/config.py"])
        card = result["matches"][0]
        self.assertEqual(card["id"], "helper-contract-and-owner-lifetime")
        evidence = next(e for e in card["evidence"] if "hf_overrides_kw/fn" in e["note"])
        self.assertIn("Parser pop alone does not prove field loss", evidence["note"])
        self.assertIn("no LLM/GPU/full-CI claim", evidence["note"])
        self.assertLessEqual(len(json.dumps(card).encode()), 8192)
        self.assertTrue(result["source_path_match"])
        self.assertEqual(result["oversized_matches_omitted"], 0)
        self.assertNotIn("qualified", result)

    def test_failed_witness_advice_is_reused_without_duplicate_or_efficacy_claims(self):
        from scout_lesson_context import lesson_suggestions

        result = lesson_suggestions("catch unmatched leaves failed witness independent oracle")
        card = next(c for c in result["matches"] if c["id"] == "test-distribution-is-not-contract")
        self.assertIn("Preserve actual failing probes", card["lesson"])
        self.assertIn("Nonzero exit alone is not a bug", card["avoid_when"])
        self.assertIn("not44 bugs", card["avoid_when"])
        self.assertTrue(any(e["url"].endswith("/issues/161") for e in card["evidence"]))
        self.assertTrue(any("0cc03ebe" in e["url"] for e in card["evidence"]))
        self.assertLessEqual(len(json.dumps(card).encode()), 8192)
        indexed = lesson_suggestions("catch handler evidence", source_urls=[
            "https://github.com/agronholm/exceptiongroup/blob/0cc03ebe0b9490092723deabbc012e7be8ca1192/src/exceptiongroup/_catch.py"])
        self.assertTrue(indexed["source_path_match"])
        self.assertEqual(indexed["matches"][0]["id"], card["id"])

    def test_rare_gpu_path_advice_separates_authorized_ci_from_peer_timings(self):
        from scout_lesson_context import lesson_suggestions

        result = lesson_suggestions("rare GPU correctness branch common path stochastic")
        card = next(c for c in result['matches'] if c['id'] == 'rare-gpu-path-common-cost')
        self.assertIn('174 passed/118 skipped', card['avoid_when'])
        self.assertIn('skipped cases are not executed coverage', card['avoid_when'])
        self.assertIn('not our independent performance reproduction', card['avoid_when'])
        self.assertIn('unauthorized workflow failure remains historical evidence', card['avoid_when'])
        self.assertTrue(any('39703701516/job/119578783734' in e['url'] for e in card['evidence']))
        self.assertTrue(any('6327257573' in e['url'] for e in card['evidence']))
        self.assertLessEqual(len(json.dumps(card).encode()), 8192)

    def test_quantized_scale_advice_keeps_both_real_storage_routes_scoped(self):
        from scout_lesson_context import lesson_suggestions

        advice = lesson_suggestions("quantized scale storage shared loader bitcast uint8 exponent")
        card = advice["matches"][0]
        self.assertEqual(card["id"], "quantized-scale-storage-before-loader-bitcast")
        self.assertEqual(card["status"], "counterexample")
        self.assertIn("registers float8_e8m0fnu", card["lesson"])
        self.assertIn("repeat the block rows before delegating", card["lesson"])
        self.assertIn("padding/dimension allegation remains unproven", card["avoid_when"])
        self.assertIn("not native model/weight-loading", card["avoid_when"])
        self.assertLessEqual(len(json.dumps(card).encode()), 8192)

    def test_producer_bitmask_layout_advice_keeps_source_only_boundary(self):
        from scout_lesson_context import lesson_suggestions

        advice = lesson_suggestions("producer bitmask fixed stride compact rows prefix sum")
        card = advice["matches"][0]
        self.assertEqual(card["id"], "producer-layout-before-prefix-sum-repair")
        self.assertEqual(card["status"], "counterexample")
        self.assertIn("grammar_idx * mask_stride", card["lesson"])
        self.assertIn("valid row count from reserved block width", card["lesson"])
        self.assertIn("actual reachable producer", card["avoid_when"])
        self.assertIn("No native consumer/model/GPU test", card["avoid_when"])
        self.assertLessEqual(len(json.dumps(card).encode()), 8192)

    def test_engram_window_advice_is_retrievable_by_exact_source_path(self):
        from scout_lesson_context import lesson_suggestions

        url = ('https://raw.githubusercontent.com/vllm-project/vllm/'
               'a0544b13f2ee6424d3aa6d03a00e1c745218dee9/'
               'vllm/models/deepseek_v41/common/engram.py')
        advice = lesson_suggestions('Engram kv_start staging', source_urls=[url])
        self.assertTrue(advice['source_path_match'])
        card = next(c for c in advice['matches'] if c['id'] == 'producer-layout-before-prefix-sum-repair')
        self.assertIn('pre-sharded staged_rows', card['lesson'])
        self.assertIn('were not executed', card['avoid_when'])
        self.assertTrue(any('tests/kernels/test_engram.py' in e['url'] for e in card['evidence']))
        self.assertEqual(advice['oversized_matches_omitted'], 0)

    def test_package_context_advice_preserves_native_and_namespace_boundaries(self):
        from scout_lesson_context import lesson_suggestions

        advice = lesson_suggestions("relative imports package context optional shim flashinfer_cubin")
        self.assertEqual(advice["status"], "ADVISORY_MATCH")
        card = advice["matches"][0]
        self.assertEqual(card["id"], "check-imported-source")
        self.assertIn("screen limit, not NO_BUG or execution authority", card["avoid_when"])
        self.assertIn("same-commit pure-Python shim", card["avoid_when"])
        self.assertIn("name.startswith('flashinfer.')", card["avoid_when"])
        self.assertIn("Source selection does not prove ABI compatibility", card["avoid_when"])
        self.assertIn("genuine distribution entry-point metadata", card["lesson"])
        evidence = next(e for e in card["evidence"] if e["url"].endswith("/6338"))
        self.assertIn("not full-suite", evidence["note"])
        self.assertIn("prospective Scout-improvement", evidence["note"])
        self.assertEqual(advice["oversized_matches_omitted"], 0)
        self.assertLessEqual(len(json.dumps(card, ensure_ascii=False).encode()), 8192)

    def test_diagnostic_requirement_advice_keeps_source_only_scope(self):
        from scout_lesson_context import lesson_suggestions

        advice = lesson_suggestions("reversed error message diagnostic requirement comparison")
        card = advice["matches"][0]
        self.assertEqual(card["id"], "diagnostic-requirement-versus-observation")
        self.assertIn("count >= N", card["lesson"])
        self.assertIn("exact boundary equality", card["lesson"])
        self.assertIn("received too few", card["avoid_when"])
        self.assertIn("neither runtime reachability", card["avoid_when"])
        self.assertEqual(advice["oversized_matches_omitted"], 0)

    def test_readinto_advice_keeps_byte_and_native_scope_boundaries(self):
        from scout_lesson_context import lesson_suggestions

        advice = lesson_suggestions("readinto typed memoryview buffer bytes position")
        self.assertEqual(advice["status"], "ADVISORY_MATCH")
        card = advice["matches"][0]
        self.assertEqual(card["id"], "readinto-buffer-validation-before-consumption")
        self.assertIn("before consuming input", card["lesson"])
        self.assertIn("not byte capacity", card["lesson"])
        self.assertIn("failure leaves the position", card["lesson"])
        self.assertIn("nbytes alone does not establish contiguity", card["avoid_when"])
        self.assertIn("not zero-copy I/O", card["avoid_when"])
        self.assertIn("prospective evidence-selection utility", card["avoid_when"])
        self.assertLessEqual(len(json.dumps(card, ensure_ascii=False).encode()), 8192)

    def test_native_registration_advice_keeps_cleanup_and_protocol_limits(self):
        from scout_lesson_context import lesson_suggestions

        advice = lesson_suggestions("newListener listener registration cancellation")
        self.assertEqual(advice["status"], "ADVISORY_MATCH")
        card = advice["matches"][0]
        self.assertEqual(card["id"], "cancellation-before-listener-registration")
        self.assertIn("before inserting the listener", card["lesson"])
        self.assertIn("after addListener returns", card["lesson"])
        self.assertIn("caller-owned listeners", card["lesson"])
        self.assertIn("correctly rejected promise alone", card["avoid_when"])
        self.assertIn("not the Node22/26 CI matrix", card["avoid_when"])
        self.assertLessEqual(len(json.dumps(card, ensure_ascii=False).encode()), 8192)

    def test_cold_thenable_advice_reaches_scout_without_native_promise_overclaim(self):
        from scout_lesson_context import lesson_suggestions

        advice = lesson_suggestions("cold thenable async iterator subscription getter")
        self.assertEqual(advice["status"], "ADVISORY_MATCH")
        card = advice["matches"][0]
        self.assertEqual(card["id"], "normalize-cold-thenables-once")
        self.assertIn("consumption happens inside then", card["lesson"])
        self.assertIn("synchronous iterator fast path", card["lesson"])
        self.assertIn("not itself double execution", card["avoid_when"])
        self.assertIn("not an upstream PR or merge", card["avoid_when"])
        self.assertLessEqual(len(json.dumps(card, ensure_ascii=False).encode()), 8192)

    def test_vector_layout_advice_reaches_scout_without_forward_only_claim(self):
        from scout_lesson_context import lesson_suggestions

        advice = lesson_suggestions("rank-one strided vector upstream gradient")
        self.assertEqual(advice["status"], "ADVISORY_MATCH")
        card = advice["matches"][0]
        self.assertEqual(card["id"], "vector-input-and-gradient-strides")
        self.assertIn("every supported input gradient", card["lesson"])
        self.assertIn("forward-only validation cannot", card["lesson"])
        self.assertIn("do not add redundant copies", card["avoid_when"])
        self.assertIn("prospective evidence-selection utility", card["avoid_when"])
        self.assertLessEqual(len(json.dumps(card, ensure_ascii=False).encode()), 8192)

    def test_resource_recovery_advice_reaches_scout_with_cache_caveat(self):
        from scout_lesson_context import lesson_suggestions

        advice = lesson_suggestions("ZeRO-3 nonpersistent recovery release")
        self.assertEqual(advice["status"], "ADVISORY_MATCH")
        card = advice["matches"][0]
        self.assertEqual(card["id"], "regression-discrimination-by-contract-cell")
        self.assertIn("finite loss", card["lesson"])
        self.assertIn("before backward/step", card["lesson"])
        self.assertIn("legitimately retains", card["avoid_when"])
        self.assertIn("not an accepted upstream PR", card["avoid_when"])
        self.assertTrue(any("12fbd66fc83042121ecba0c8b66810d3656b8e71" in e["url"]
                            for e in card["evidence"]))
        self.assertLessEqual(len(json.dumps(card, ensure_ascii=False).encode()), 8192)

    def test_dma_teardown_advice_retains_dependency_and_evidence_limits(self):
        result = notes.search("RDMA DMA teardown deregistration failure buffers")
        card = result["matches"][0]["card"]
        self.assertEqual(card["id"], "dma-teardown-failure-retention")
        self.assertEqual(card["status"], "counterexample")
        self.assertIn("independent resource may be safe", card["avoid_when"])
        self.assertIn("source evidence", card["avoid_when"])
        self.assertIn("native RDMA failure-injection", card["avoid_when"])
        self.assertLessEqual(len(json.dumps(card, ensure_ascii=False).encode()), 8192)

    def test_packed_prefill_advice_keeps_version_and_execution_scope(self):
        result = notes.search("KDA packed token sequence count FlashInfer ordinary prefill")
        card = result["matches"][0]["card"]
        self.assertEqual(card["id"], "packed-prefill-capability-boundary")
        self.assertIn("total_tokens > num_sequences", card["lesson"])
        self.assertIn("specific to the cited FlashInfer version", card["avoid_when"])
        self.assertIn("not official registered-test", card["avoid_when"])
        self.assertLessEqual(len(json.dumps(card, ensure_ascii=False).encode()), 8192)

    def test_uninitialized_local_advice_retains_enclosing_assignment_and_scope(self):
        from scout_lesson_context import lesson_suggestions

        # Production intake supplies the immutable source URL too. Generic word
        # overlap is advisory, not a semantic top-three relevance guarantee.
        actual = lesson_suggestions(
            "uninitialized Python local walrus enclosing guards",
            source_urls=[
                "https://raw.githubusercontent.com/sgl-project/sglang/"
                "11bfd868ac36c0d5c7089c3f1a65ed575feb5540/"
                "python/sglang/srt/layers/attention/attention_registry.py"
            ],
        )
        self.assertTrue(actual["source_path_match"])
        card = actual["matches"][0]
        self.assertEqual(card["id"], "consumer-contract-before-regression")
        self.assertIn("clipped branch cannot establish absence", card["lesson"])
        evidence = [e for e in card["evidence"] if "attention_registry.py" in e["url"]]
        self.assertEqual(len(evidence), 1)
        self.assertIn("cfg := mambaish_config", evidence[0]["note"])
        self.assertIn("not GPU execution", evidence[0]["note"])
        host = next(e for e in card["evidence"] if "host_memory.py" in e["url"])
        self.assertIn("/mem_cache/host_memory.py", host["url"])
        self.assertIn("Without the explicit SGLANG_HICACHE_HOST_MEMORY_BYTES override", host["note"])
        self.assertIn("Static invariant only", host["note"])
        self.assertEqual(actual["oversized_matches_omitted"], 0)
        self.assertLessEqual(len(json.dumps(actual["matches"][0]).encode()), 8192)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name) / "lessons"
        self.card = {
            "id": "graph-overhead",
            "title": "Graph launch overhead",
            "applies_when": "Measuring graph replay.",
            "lesson": "Measure the production execution mode.",
            "avoid_when": "Only eager execution is used.",
            "evidence": [
                {"url": "https://docs.python.org/3/", "note": "Context only."}
            ],
            "status": "hypothesis",
        }

    def write_card(self, card):
        self.directory.mkdir(exist_ok=True)
        path = self.directory / (card["id"] + ".json")
        path.write_text(json.dumps(card), encoding="utf-8")
        return path

    def test_add_exact_repeat_and_explicit_update(self):
        result = notes.add_note(self.card, self.directory)
        path = Path(result["source"])
        original = path.read_bytes()
        original_time = path.stat().st_mtime_ns
        self.assertEqual(
            "unchanged", notes.add_note(self.card, self.directory)["action"]
        )
        self.assertEqual(original_time, path.stat().st_mtime_ns)
        changed = dict(self.card, status="validated")
        with self.assertRaisesRegex(ValueError, "--replace"):
            notes.add_note(changed, self.directory)
        self.assertEqual(original, path.read_bytes())
        self.assertEqual(
            "replaced", notes.add_note(changed, self.directory, replace=True)["action"]
        )
        self.assertEqual("validated", notes.read_card(path)["status"])

    def test_cross_id_title_or_content_duplicates_do_not_write(self):
        notes.add_note(self.card, self.directory)
        variants = [
            dict(
                self.card,
                id="other-title",
                title=" GRAPH: launch overhead! ",
                lesson="Changed lesson.",
            ),
            dict(
                self.card,
                id="other-content",
                title="Another title",
                lesson="MEASURE the production execution mode!",
            ),
        ]
        for variant in variants:
            with self.subTest(id=variant["id"]):
                result = notes.add_note(variant, self.directory)
                self.assertEqual(
                    ("duplicate", self.card["id"]), (result["action"], result["id"])
                )
                self.assertFalse((self.directory / (variant["id"] + ".json")).exists())

    def test_replacement_cannot_duplicate_another_lesson(self):
        notes.add_note(self.card, self.directory)
        other = dict(
            self.card, id="other", title="Different title", lesson="Different lesson"
        )
        notes.add_note(other, self.directory)
        with self.assertRaisesRegex(ValueError, "duplicates"):
            notes.add_note(
                dict(other, lesson=self.card["lesson"]), self.directory, replace=True
            )
        with self.assertRaisesRegex(ValueError, "existing lesson"):
            notes.add_note(
                dict(other, id="missing", title="Missing", lesson="Missing content"),
                self.directory,
                replace=True,
            )
        with self.assertRaisesRegex(ValueError, "existing lesson"):
            notes.add_note(dict(other, id="missing"), self.directory, replace=True)

    def test_bad_ids_and_private_evidence_rejected_before_writing(self):
        for bad_id in (
            "../escape",
            "a/b",
            "a\\b",
            "UPPER",
            "..",
            "C:drive",
            "a" * 81,
            "con",
            "lpt1",
        ):
            with self.subTest(id=bad_id), self.assertRaises(ValueError):
                notes.add_note(dict(self.card, id=bad_id), self.directory)
        for url in (
            "file:///tmp/run",
            "http://127.0.0.1/x",
            "http://10.0.0.2",
            "https://host.internal/run",
            "https://localhost/",
            "https://user:secret@example.com/x",
            "https://example.com:invalid",
        ):
            card = copy.deepcopy(self.card)
            card["evidence"][0]["url"] = url
            with self.subTest(url=url), self.assertRaises(ValueError):
                notes.add_note(card, self.directory)
        self.assertFalse(self.directory.exists())

    def test_check_catches_hand_edited_duplicates_and_filename_mismatch(self):
        self.write_card(self.card)
        duplicate = dict(self.card, id="duplicate", title="graph LAUNCH overhead!")
        path = self.write_card(duplicate)
        with self.assertRaisesRegex(ValueError, "Duplicate title"):
            notes.read_cards(self.directory)
        path.unlink()
        (self.directory / "graph-overhead.json").rename(self.directory / "wrong.json")
        with self.assertRaisesRegex(ValueError, "Filename"):
            notes.read_cards(self.directory)

    def test_cli_invalid_json_and_missing_file_return_json_error(self):
        bad_file = Path(self.temp.name) / "bad.json"
        bad_file.write_text("{broken", encoding="utf-8")
        for source in (bad_file, Path(self.temp.name) / "missing.json"):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                status = notes.main(
                    ["--directory", str(self.directory), "add", "--file", str(source)]
                )
            self.assertEqual(1, status)
            self.assertIn("error", json.loads(output.getvalue()))
        self.assertFalse(self.directory.exists())

    def test_search_is_deterministic_bounded_and_advisory(self):
        for card_id in ("zeta", "alpha", "delta", "beta"):
            notes.add_note(
                dict(
                    self.card,
                    id=card_id,
                    title=f"Graph {card_id}",
                    lesson=f"Recommendation for {card_id}",
                ),
                self.directory,
            )
        result = notes.search("GRAPH", self.directory)
        self.assertEqual(
            ["alpha", "beta", "delta"], [m["card"]["id"] for m in result["matches"]]
        )
        self.assertEqual(result, notes.search("GRAPH", self.directory))
        self.assertEqual(
            1, len(notes.search("graph", self.directory, limit=1)["matches"])
        )
        self.assertEqual([], notes.search("unmatched", self.directory)["matches"])
        self.assertIn("Advisory", result["caution"])
        self.assertTrue(Path(result["matches"][0]["source"]).is_file())
        for query, limit in (("", 3), ("!!!", 3), ("graph", 0)):
            with self.assertRaises(ValueError):
                notes.search(query, self.directory, limit)

    def test_invalid_structure_is_reported_not_silently_skipped(self):
        for card in (
            [],
            dict(self.card, status="ready"),
            dict(self.card, evidence=[]),
            dict(self.card, extra="private receipt"),
        ):
            with self.subTest(card=card), self.assertRaises(ValueError):
                notes.validate(card)
        self.directory.mkdir()
        (self.directory / "broken.json").write_text("[1]", encoding="utf-8")
        with self.assertRaises(ValueError):
            notes.search("graph", self.directory)

    def test_symlink_card_cannot_escape_library(self):
        outside = Path(self.temp.name) / "outside.json"
        outside.write_text(json.dumps(self.card), encoding="utf-8")
        self.directory.mkdir()
        try:
            (self.directory / "graph-overhead.json").symlink_to(outside)
        except OSError:
            self.skipTest("Symlink creation unavailable on this host")
        with self.assertRaisesRegex(ValueError, "inside the library"):
            notes.add_note(self.card, self.directory, replace=True)
        self.assertEqual(self.card, json.loads(outside.read_text(encoding="utf-8")))

    def test_curated_library_validates_and_excludes_archives(self):
        from scout_lesson_context import MAX_CARD_BYTES
        cards = notes.read_cards(notes.DEFAULT_DIRECTORY)
        self.assertGreaterEqual(len(cards), 4)
        for path, card in cards:
            with self.subTest(card=path.name):
                self.assertLessEqual(
                    len(json.dumps(card, ensure_ascii=False).encode()), MAX_CARD_BYTES,
                    'Structurally valid advice can still be omitted by the live adapter budget',
                )
        result = notes.search("precision graph production", limit=20)
        self.assertTrue(result["matches"])
        self.assertTrue(
            all(
                Path(m["source"]).parent == notes.DEFAULT_DIRECTORY
                for m in result["matches"]
            )
        )

    def test_consumer_impact_advice_is_retrievable_with_its_limits(self):
        result = notes.search("intermediate CSV consumer normalization config", limit=3)
        advice = next(
            match["card"]
            for match in result["matches"]
            if match["card"]["id"] == "production-path-and-impact"
        )
        self.assertIn("selected configs and errors", advice["lesson"])
        self.assertIn("own documented contract", advice["avoid_when"])
        self.assertIn("does not prove all consumers safe", advice["avoid_when"])
        self.assertTrue(
            any(
                item["url"] == "https://github.com/ROCm/aiter/pull/6303"
                for item in advice["evidence"]
            )
        )

    def test_native_offset_state_validation_is_retrievable(self):
        result = notes.search("ctypes seek native offset buffered position", limit=3)
        advice = next(match["card"] for match in result["matches"]
                      if match["card"]["id"] == "native-offset-validation-before-state-mutation")
        self.assertIn("seek(2**64)", advice["lesson"])
        self.assertIn("then commit the state", advice["lesson"])
        self.assertIn("Later CI and merge are separate evidence", advice["avoid_when"])
        self.assertIn("neither proves FUSE/cloud behavior", advice["avoid_when"])
        self.assertTrue(any(item["url"].endswith("issues/7657") for item in advice["evidence"]))
        self.assertTrue(any(item["url"].endswith("pull/7859") for item in advice["evidence"]))

    def test_kernel_geometry_units_are_retrievable_without_a_cuda_claim(self):
        from scout_lesson_context import lesson_suggestions

        result = notes.search("swizzle int4 shared memory allocation", limit=3)
        advice = result["matches"][0]["card"]
        self.assertEqual(advice["id"], "kernel-swizzle-allocation-units")
        self.assertIn("instantiate actual template constants", advice["lesson"])
        self.assertIn("not a four-bit scalar", advice["lesson"])
        evidence = [item for item in advice["evidence"] if "TransformerEngine" in item["url"]]
        self.assertEqual(len(evidence), 2)
        self.assertTrue(any("not CUDA execution" in item["note"] for item in evidence))
        actual = lesson_suggestions("swizzle int4 shared memory allocation")
        self.assertEqual(actual["matches"], [advice])
        self.assertEqual(actual["oversized_matches_omitted"], 0)
        self.assertLessEqual(len(json.dumps(advice).encode()), 8192)
        source_bound = lesson_suggestions("production correctness regression",
                                          source_urls=[evidence[0]["url"]])
        self.assertEqual(source_bound["matches"], [advice])
        self.assertTrue(source_bound["source_path_match"])
        posix = notes.search("POSIX RLIMIT_FSIZE ftruncate shared memory allocation")
        self.assertEqual(posix["matches"][0]["card"]["id"],
                         "file-size-limits-include-posix-shared-memory")

    def test_inherited_test_fixture_counterexample_is_retrievable(self):
        result = notes.search("unittest inherited fixture exclusive file", limit=3)
        advice = next(match["card"] for match in result["matches"]
                      if match["card"]["id"] == "unittest-inherited-fixture-coverage")
        self.assertIn("SummaryTests", advice["lesson"])
        self.assertIn("deliberately shared contract tests", advice["avoid_when"])
        self.assertIn("not the full Redis/MySQL/TiKV CI matrix", advice["avoid_when"])
        self.assertTrue(any("70e513d6" in item["url"] for item in advice["evidence"]))

    def test_dependency_file_limit_advice_reaches_real_setup_source(self):
        from scout_lesson_context import lesson_suggestions

        result = lesson_suggestions(
            "offline wheel expanded native dependency file size RLIMIT_FSIZE",
            source_urls=[(
                "https://raw.githubusercontent.com/deepspeedai/DeepSpeed/"
                "8a47f98915b9e6dab61f877d889f1f257274da4c/setup.py"
            )],
        )
        self.assertTrue(result["source_path_match"])
        advice = result["matches"][0]
        self.assertEqual(advice["id"], "file-size-limits-include-posix-shared-memory")
        self.assertIn("1405568", advice["lesson"])
        self.assertIn("stopped before DeepSpeed import", advice["lesson"])
        self.assertIn("no evidence about norm or training behavior", advice["avoid_when"])
        self.assertLessEqual(len(json.dumps(advice).encode()), 8192)


if __name__ == "__main__":
    unittest.main()
