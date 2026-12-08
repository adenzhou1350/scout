"""Do not fill an optional read slot after a complete explicit definition.

Offline producer/real AST-selector checks; no provider, network or execution.
"""

import json
import hashlib
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import kimi_scout as scout
import kimi_scout_research as research
from scout_requested_definition import requested_function_window
from kimi_scout_context import PublicContext
from tests.test_kimi_scout_research import Context


REPO = "a/b"
PATH = "src/context.py"
OTHER = "src/unrelated.py"
RAW = "class TreeComponent:\n    def __init__(self):\n        self._session_leaves = defaultdict(set)\n"


class ExactDefinitionReadTests(unittest.TestCase):
    def test_unresolved_owner_observation_reaches_final_packet_without_a_body_claim(self):
        raw = '# load_weights is delegated\ndef FusedMoEFactory():\n    pass\n'
        _, packet, _ = self.run_followup(
            request='definition(FusedMoE.load_weights)', raw=raw,
            ranked_paths=[PATH], actual_reader=True,
        )
        source = next(s for s in packet['sources'] if s['url'].endswith('/' + PATH)
                      and 'requested_owner_declaration' in s)
        self.assertEqual(source['requested_owner_declaration']['requested'], 'FusedMoE.load_weights')
        self.assertNotIn('requested_definition', source)
        self.assertLessEqual(len((scout.SYSTEM + scout.dumps(packet)).encode()), scout.MAX_INPUT_BYTES)

    def test_missing_class_observation_also_reaches_inherited_primary(self):
        raw = 'class ActualLinear:\n    def apply(self):\n        return 1\n'
        calls, packet, _ = self.run_followup(
            request='definition(HistoricalLinear)', raw=raw,
            ranked_paths=[OTHER], actual_reader=True,
        )
        self.assertEqual(calls, [OTHER])  # No extra read or search slot.
        primary = packet['sources'][0]
        self.assertTrue(primary['url'].endswith('/' + PATH))
        self.assertIn('requested_identifier_absence', primary)
        absent = primary['requested_identifier_absence']
        self.assertEqual(absent['identifiers'], ['HistoricalLinear'])
        self.assertEqual(absent['source_url'], primary['url'])
        self.assertEqual(absent['source_sha256'], hashlib.sha256(raw.encode()).hexdigest())
        other = next(s for s in packet['sources'] if s['url'].endswith('/' + OTHER))
        self.assertEqual(other['requested_identifier_absence']['source_url'], other['url'])
        self.assertNotEqual(absent['source_url'], other['url'])
        self.assertIn('Not repository-wide absence', absent['scope'])

    def test_inherited_absence_needs_verified_full_file_not_just_visible_window(self):
        for raw, blob in (
            ('class ActualLinear: pass\n' + '\n' * 200 + '# HistoricalLinear\n', None),
            ('class ActualLinear: pass\n', 'e' * 40),
        ):
            with self.subTest(blob=blob):
                calls, packet, _ = self.run_followup(
                    request='definition(HistoricalLinear)', raw=raw,
                    ranked_paths=[OTHER], actual_reader=True, snapshot_blob=blob,
                )
                self.assertEqual(calls, [OTHER])
                self.assertNotIn('requested_identifier_absence', packet['sources'][0])

    def test_implicit_name_request_does_not_annotate_inherited_primary(self):
        calls, packet, _ = self.run_followup(
            request='Please inspect HistoricalLinear', raw='class ActualLinear: pass\n',
            ranked_paths=[OTHER], actual_reader=True,
        )
        self.assertEqual(calls, [OTHER])
        self.assertNotIn('requested_identifier_absence', packet['sources'][0])

    def run_followup(
        self,
        request="definition(TreeComponent.__init__)",
        *,
        complete=True,
        test_request=None,
        references=None,
        imports=None,
        continuation=None,
        definition_metadata=True,
        ranked_paths=None,
        observed_text="current_leaves = self._session_leaves[session_id]",
        raw=RAW,
        code_search=False,
        target_path=PATH,
        other_text="unrelated fallback source TreeComponent",
        other_path=OTHER,
        primary_metadata=None,
        sibling_cached_raw=None,
        snapshot_blob=None,
        actual_reader=False,
        expect_emitted=True,
    ):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            scout.initialize(root)
            config = root / "config.json"
            config.write_text(
                json.dumps(
                    {
                        "objective": "Offline read admission",
                        "queue_target": 4,
                        "repos": [
                            {
                                "repo": REPO,
                                "source_prefixes": ["src/"],
                                "question": "Inspect the contract",
                            }
                        ],
                    }
                )
            )
            ctx = Context()
            ctx.cached_source_text = lambda *args: (
                sibling_cached_raw if sibling_cached_raw is not None and args[-1] == other_path else raw
            )
            ctx.code_search_paths = lambda *args, **kwargs: [other_path]
            calls = []
            reader = PublicContext(root)

            def snapshot(*args, **kwargs):
                return {
                    "commit": ctx.revision,
                    "files": [target_path, other_path, "tests/test_context.py"],
                    "blobs": {target_path: snapshot_blob or hashlib.sha1(b"blob " + str(len(raw.encode())).encode() + b"\0" + raw.encode()).hexdigest(), other_path: "c" * 40},
                }

            def source(repo, commit, path, **kwargs):
                calls.append(path)
                text = raw if path == target_path else other_text
                if actual_reader:
                    with (
                        patch.object(reader, "snapshot", side_effect=snapshot),
                        patch.object(reader, "_source_text", return_value=(text, "fixture")),
                    ):
                        return reader.source(repo, commit, path, **kwargs)
                result = {
                    "url": f"https://raw.githubusercontent.com/{repo}/{commit}/{path}",
                    "text": text,
                }
                target = requested_function_window(
                    raw.splitlines(), kwargs.get("request_hints")
                )
                if path == target_path and target is not None:
                    result["text"] = "\n".join(
                        raw.splitlines()[target["start_line"] - 1:target["end_line"]]
                    )
                    result.update(
                        requested_definition=target if definition_metadata else None,
                        requested_definition_complete=complete,
                    )
                return result

            with patch.object(
                research, "lesson_suggestions", return_value={"status": "NO_MATCH"}
            ):
                producer = research.ResearchProducer(root, config, context=ctx)
                producer.lessons = []
                spec = producer.config["repos"][0]
                spec["followup_import_context"] = bool(imports)
                spec["followup_code_search"] = code_search
                parent_sources = [
                    {
                        "url": f"https://raw.githubusercontent.com/{REPO}/{ctx.revision}/{target_path}",
                        "text": observed_text,
                        **(primary_metadata or {}),
                    }
                ]
                if sibling_cached_raw is not None:
                    parent_sources.append({
                        "url": f"https://raw.githubusercontent.com/{REPO}/{ctx.revision}/{other_path}",
                        "text": sibling_cached_raw,
                    })
                producer.emit(
                    "parent",
                    spec,
                    parent_sources,
                    "source_audit",
                )
                with scout.connect(root) as db:
                    db.execute(
                        "UPDATE jobs SET state='NEEDS_CONTEXT',finished=?,result=?",
                        (
                            time.time(),
                            scout.dumps(
                                {
                                    "analysis": {
                                        "title": "Context field",
                                        "hypothesis": "Check initialization",
                                        "decision": "needs_context",
                                        "next_check": request,
                                        "evidence": [],
                                    }
                                }
                            ),
                        ),
                    )
                progress = {}
                with (
                    patch.object(ctx, "snapshot", side_effect=snapshot),
                    patch.object(ctx, "source", side_effect=source),
                    patch.object(ctx, "duplicate_sources", return_value=[]),
                    patch.object(
                        research, "relevant_paths",
                        return_value=[target_path, other_path] if ranked_paths is None else ranked_paths,
                    ),
                    patch.object(
                        research, "continuation_request", return_value=continuation
                    ),
                    patch.object(research, "contract_requests", return_value=[]),
                    patch.object(
                        research, "followup_test_request", return_value=test_request
                    ),
                    patch.object(
                        research, "reference_requests", return_value=references or []
                    ),
                    patch.object(
                        research, "import_requests", return_value=imports or []
                    ),
                ):
                    self.assertEqual(producer.followup(spec, progress), expect_emitted)
                with scout.connect(root) as db:
                    if not expect_emitted:
                        self.assertEqual(db.execute('SELECT count(*) FROM jobs').fetchone()[0], 1)
                        return calls, None, progress
                    packet = json.loads(
                        db.execute(
                            "SELECT packet FROM jobs WHERE name!='parent' ORDER BY created DESC LIMIT 1"
                        ).fetchone()[0]
                    )
                return calls, packet, progress

    def test_complete_explicit_definition_does_not_fetch_unrequested_fallback(self):
        calls, packet, progress = self.run_followup()
        self.assertEqual(calls, [PATH])
        self.assertIn("defaultdict(set)", scout.dumps(packet))
        self.assertNotIn("unrelated fallback source", scout.dumps(packet))
        self.assertEqual(progress["satisfied_definition_optional_reads_omitted"], 1)

    def test_same_named_backend_cannot_displace_primary_class_method(self):
        raw = (
            'class TreeComponent:\n'
            '    def load(self):\n        return self.mapping()\n'
            '    def mapping(self):\n        return "native backend"\n'
        )
        calls, packet, progress = self.run_followup(
            request='definition(TreeComponent.mapping)', raw=raw,
            ranked_paths=[OTHER, PATH], code_search=True,
            sibling_cached_raw=raw.replace('native backend', 'other backend'),
            primary_metadata=dict(start_line=2, end_line=3,
                python_definition_context=dict(definitions=[dict(
                    qualified_name='TreeComponent.load', start_line=2, end_line=3)])),
        )
        self.assertEqual(calls, [PATH])
        self.assertIn('native backend', packet['sources'][-1]['text'])
        self.assertNotIn('other backend', scout.dumps(packet))
        self.assertNotIn('code_search_requests', progress)
        self.assertTrue(packet['sources'][-1]['requested_definition_complete'])

    def test_absent_qualified_member_reaches_final_packet_in_its_verified_class_file(self):
        raw = 'class TreeComponent(ImportedParent):\n    def load(self):\n        return 1\n'
        calls, packet, progress = self.run_followup(
            request='definition(TreeComponent.finish_streaming)', raw=raw,
            ranked_paths=[OTHER, PATH], code_search=True, actual_reader=True,
        )
        self.assertEqual(calls[0], PATH)
        self.assertLessEqual(len(calls), 2)
        self.assertNotIn('code_search_requests', progress)
        source = next(s for s in packet['sources']
                      if s['url'].endswith('/' + PATH) and 'requested_identifier_absence' in s)
        observation = source['requested_identifier_absence']
        self.assertEqual(observation['identifiers'], ['finish_streaming'])
        self.assertEqual(observation['source_url'], source['url'])
        self.assertEqual(observation['source_sha256'], hashlib.sha256(raw.encode()).hexdigest())
        self.assertIn('ImportedParent', source['text'])
        self.assertNotIn('requested_definition_complete', source)
        self.assertIn('Not repository-wide absence', observation['scope'])
        self.assertLessEqual(len((scout.SYSTEM + scout.dumps(packet)).encode()), scout.MAX_INPUT_BYTES)

    def test_explicit_definition_precedes_incidental_kernel_launch(self):
        calls, _, _ = self.run_followup(
            observed_text="120: incidental_kernel[(n,)]()",
        )
        self.assertEqual(calls, [PATH])

    def test_explicit_references_precedes_incidental_kernel_launch(self):
        calls, _, _ = self.run_followup(
            request="references(block_tables_ptr)",
            observed_text="120: incidental_kernel[(n,)]()",
            references=[{"path": PATH, "start": 80, "max_lines": 80}],
        )
        self.assertEqual(calls, [PATH])

    def test_malformed_explicit_target_does_not_select_another_kernel(self):
        calls, _, _ = self.run_followup(
            request="definition(Owner..method)",
            observed_text="120: incidental_kernel[(n,)]()",
        )
        self.assertEqual(calls, [PATH, OTHER])

    def test_incomplete_definition_keeps_the_existing_fallback(self):
        calls, _, progress = self.run_followup(complete=False)
        self.assertEqual(calls, [PATH, OTHER])
        self.assertNotIn("satisfied_definition_optional_reads_omitted", progress)

    def test_cached_qualified_target_precedes_an_unrelated_ranked_path(self):
        calls, packet, _ = self.run_followup(ranked_paths=[OTHER, PATH])
        self.assertEqual(calls, [PATH])
        self.assertIn("defaultdict(set)", scout.dumps(packet))
        self.assertNotIn("unrelated fallback source", scout.dumps(packet))

    def test_cached_qualified_target_precedes_enabled_code_search(self):
        calls, packet, progress = self.run_followup(
            ranked_paths=[OTHER, PATH], code_search=True,
        )
        self.assertEqual(calls, [PATH])
        self.assertNotIn("code_search_requests", progress)
        self.assertTrue(packet["sources"][-1]["requested_definition_complete"])
        self.assertNotIn("unrelated fallback source", scout.dumps(packet))

    def test_equivalent_lookup_spellings_reach_the_complete_guard_in_first_followup(self):
        raw = ("class Worker:\n"
               "    def prepare(self, value):\n"
               "        if value is None:\n"
               "            return None, None, None\n"
               "        return value, value, value\n")
        calls, packet, progress = self.run_followup(
            request="请求 definition(Worker.prepare)（或 definition(prepare)）",
            raw=raw, ranked_paths=[OTHER, PATH], code_search=True, actual_reader=True,
        )
        self.assertEqual(calls[0], PATH)
        self.assertLessEqual(len(calls), 2)
        self.assertNotIn("code_search_requests", progress)
        source = next(s for s in packet["sources"] if s.get("requested_definition_complete"))
        self.assertTrue(source["url"].endswith("/" + PATH))
        self.assertEqual(source["requested_definition"],
                         dict(name="prepare", start_line=2, end_line=5))
        self.assertIn("return None, None, None", source["text"])

    def test_cached_module_function_precedes_other_variant_search(self):
        raw = "def encode_messages(messages):\n    return list(messages)\n"
        calls, packet, progress = self.run_followup(
            request="definition(encode_messages); then inspect the thinking policy",
            raw=raw, observed_text="1: def encode_messages(messages):",
            ranked_paths=[OTHER, PATH], code_search=True, actual_reader=True,
            other_text="def encode_messages(messages):\n    return []\n",
        )
        self.assertEqual(calls, [PATH])
        self.assertNotIn("code_search_requests", progress)
        source = next(s for s in packet["sources"] if s.get("requested_definition_complete"))
        self.assertTrue(source["url"].endswith("/" + PATH))
        self.assertEqual(source["requested_definition"]["name"], "encode_messages")
        self.assertIn("return list(messages)", source["text"])
        self.assertEqual(progress["satisfied_definition_optional_reads_omitted"], 1)

    def test_unicode_prose_keeps_cached_owner_ahead_of_lexical_backend(self):
        calls, packet, progress = self.run_followup(
            request="请求definition(TreeComponent.__init__)，再检查调用者",
            ranked_paths=[OTHER, PATH], code_search=True,
        )
        self.assertEqual(calls, [PATH])
        self.assertNotIn("code_search_requests", progress)
        self.assertTrue(packet["sources"][-1]["requested_definition_complete"])
        self.assertNotIn("unrelated fallback source", scout.dumps(packet))

    def test_literal_unqualified_definition_file_precedes_global_symbol_search(self):
        for filename in (PATH, "context.py"):
            with self.subTest(filename=filename):
                calls, _, progress = self.run_followup(
                    request=f"definition(resolve) in {filename}",
                    raw="def resolve():\n    return []\n", code_search=True,
                    other_text="unrelated fallback source resolve SamplingMask",
                )
                self.assertEqual(calls, [PATH])
                self.assertNotIn("code_search_requests", progress)

    def test_rust_definition_filename_keeps_the_requested_file_in_read_budget(self):
        path = "rust/src/client/protocol/sampling_mask.rs"
        for request in (
            "definition(resolve) in sampling_mask.rs; references(SamplingMask)",
            f"Read the complete {path}, especially resolve; references(SamplingMask)",
        ):
            with self.subTest(request=request):
                calls, packet, progress = self.run_followup(
                    request=request,
                    raw="impl SamplingMask {\n    pub fn resolve(&self) {}\n}\n",
                    target_path=path, code_search=True,
                    other_text="unrelated fallback source resolve SamplingMask",
                )
                self.assertEqual(calls[0], path)
                self.assertLessEqual(len(calls), 2)
                self.assertNotIn("code_search_requests", progress)
                self.assertTrue(any(path in source["url"] for source in packet["sources"]))

    def test_foreign_partial_paths_keep_search(self):
        for request in (
            "definition(resolve) in foreign/context.py",
            "references(TreeComponent) in foreign/context.py",
        ):
            with self.subTest(request=request):
                calls, _, progress = self.run_followup(
                    request=request, code_search=True,
                    raw="def resolve():\n    return []\n",
                    other_text="unrelated fallback source resolve TreeComponent",
                )
                self.assertEqual(calls, [OTHER])
                self.assertEqual(progress["code_search_requests"], 1)

    def test_reference_request_with_explicit_filename_keeps_that_read_first(self):
        calls, _, progress = self.run_followup(
            request="Read context.py and references(TreeComponent)", code_search=True,
            # Include an actual use: declaration-only files intentionally hand
            # a references request to the existing cross-file search route.
            raw=RAW + "\ncomponent = TreeComponent()\n",
        )
        self.assertEqual(calls[0], PATH)
        self.assertLessEqual(len(calls), 2)
        self.assertNotIn("code_search_requests", progress)

    def test_literal_path_hint_does_not_guess_a_foreign_or_partial_basename(self):
        path = "rust/src/client/protocol/sampling_mask.rs"
        other = "aaa/config.py"
        snapshot = {"files": [other, path]}

        def first(request):
            return research.relevant_paths(snapshot, f"{other} {path}", priority_hints=request)[0]

        for request in ("sampling_mask.rs", f"definition(resolve) in {path}"):
            self.assertEqual(first(request), path)
        for request in ("other/sampling_mask.rs", "sampling_mask.rs_extra", "prefixsampling_mask.rs"):
            self.assertEqual(first(f"{request}; read {other}"), other)

    def test_ambiguous_basename_keeps_search_but_exact_path_precedes_it(self):
        other = "other/context.py"
        for filename, expected, searched in (("context.py", [other], True), (PATH, [PATH], False)):
            with self.subTest(filename=filename):
                calls, _, progress = self.run_followup(
                    request=f"definition(resolve) in {filename}",
                    raw="def resolve():\n    return []\n", code_search=True,
                    other_path=other, other_text="unrelated fallback source resolve",
                )
                self.assertEqual(calls, expected)
                self.assertEqual("code_search_requests" in progress, searched)

    def test_ineligible_cached_target_does_not_suppress_code_search(self):
        calls, _, progress = self.run_followup(
            ranked_paths=[OTHER], code_search=True,
            other_text='class TreeComponent:\n    def __init__(self):\n        self.from_search = True\n',
            actual_reader=True,
        )
        self.assertEqual(calls, [OTHER])
        self.assertEqual(progress["code_search_requests"], 1)

    def test_cached_target_reserved_for_test_request_keeps_search_fallback(self):
        calls, _, progress = self.run_followup(
            code_search=True,
            test_request={"path": PATH, "max_lines": 80},
            other_text='class TreeComponent:\n    def __init__(self):\n        self.from_search = True\n',
            actual_reader=True,
        )
        self.assertEqual(calls, [OTHER])
        self.assertEqual(progress["code_search_requests"], 1)

    def test_search_index_hit_without_requested_method_does_not_emit_evidence(self):
        calls, packet, progress = self.run_followup(
            ranked_paths=[OTHER], code_search=True,
            other_text='class TreeComponent:\n    pass\n', actual_reader=True,
            expect_emitted=False,
        )
        self.assertEqual(calls, [OTHER])
        self.assertIsNone(packet)
        self.assertEqual(progress['code_search_requests'], 1)

    def test_cached_target_does_not_add_an_ineligible_path(self):
        calls, _, _ = self.run_followup(ranked_paths=[OTHER])
        self.assertEqual(calls, [OTHER])

    def test_truthy_non_boolean_completeness_does_not_skip(self):
        calls, _, _ = self.run_followup(complete=1)
        self.assertEqual(calls, [PATH, OTHER])

    def test_missing_target_metadata_does_not_skip(self):
        calls, _, _ = self.run_followup(definition_metadata=False)
        self.assertEqual(calls, [PATH, OTHER])

    def test_plain_prose_is_not_a_single_explicit_request(self):
        calls, _, progress = self.run_followup("Inspect TreeComponent.__init__")
        self.assertEqual(calls, [PATH, OTHER])
        self.assertNotIn("satisfied_definition_optional_reads_omitted", progress)

    def test_multiple_explicit_definitions_are_not_silently_shortened(self):
        calls, _, _ = self.run_followup(
            "definition(TreeComponent.__init__) definition(other)"
        )
        self.assertEqual(calls, [PATH, OTHER])

    def test_two_cached_owner_definitions_replace_two_unrelated_slots(self):
        raw = RAW + "    def clear(self):\n        self._session_leaves.clear()\n"
        calls, packet, _ = self.run_followup(
            "definition(TreeComponent.__init__) definition(TreeComponent.clear)",
            raw=raw,
            test_request={"path": "tests/test_context.py", "max_lines": 80},
        )
        self.assertEqual(calls, [PATH, PATH])
        definitions = [s["requested_definition"]["name"] for s in packet["sources"]
                       if s.get("requested_definition")]
        self.assertEqual(definitions, ["__init__", "clear"])
        self.assertNotIn("unrelated fallback source", scout.dumps(packet))

    def test_pair_does_not_admit_an_ineligible_cached_path(self):
        calls, _, _ = self.run_followup(
            "definition(TreeComponent.__init__) definition(TreeComponent.clear)",
            raw=RAW + "    def clear(self):\n        pass\n",
            ranked_paths=[OTHER],
        )
        self.assertEqual(calls, [OTHER])

    def test_repeated_explicit_markers_keep_the_existing_fallback(self):
        calls, _, _ = self.run_followup(
            "definition(TreeComponent.__init__) definition(TreeComponent.__init__)"
        )
        self.assertEqual(calls, [PATH, OTHER])

    def test_continuation_is_not_silently_shortened(self):
        calls, _, _ = self.run_followup(
            continuation={"path": PATH, "start": 1, "max_lines": 80, "tail_start": 81}
        )
        self.assertEqual(calls, [PATH, PATH])

    def test_companion_test_is_not_dropped(self):
        calls, _, _ = self.run_followup(
            test_request={"path": "tests/test_context.py", "max_lines": 80}
        )
        self.assertEqual(calls, [PATH, "tests/test_context.py"])

    def test_requested_reference_reads_are_not_shortened(self):
        calls, _, _ = self.run_followup(
            "definition(TreeComponent.__init__) references(field)",
            references=[
                {"path": PATH, "start": 1, "max_lines": 80},
                {"path": OTHER, "start": 1, "max_lines": 80},
            ],
        )
        self.assertEqual(calls, [PATH, OTHER])

    def test_import_hop_is_not_dropped(self):
        calls, _, _ = self.run_followup(imports=[{"path": OTHER, "max_lines": 80}])
        self.assertEqual(calls, [PATH, OTHER])

    def test_cached_method_precedes_unrelated_lexical_read_but_keeps_import(self):
        imported = "tests/test_context.py"
        calls, packet, _ = self.run_followup(
            ranked_paths=[OTHER, PATH],
            imports=[{"path": imported, "max_lines": 80}],
        )
        self.assertEqual(calls, [PATH, imported])
        self.assertTrue(any(
            source.get("requested_definition_complete") is True
            for source in packet["sources"]
        ))
        self.assertLessEqual(len(calls), 2)

    def test_drifted_cache_does_not_displace_import_fallback(self):
        imported = "tests/test_context.py"
        calls, _, _ = self.run_followup(
            ranked_paths=[OTHER, PATH], snapshot_blob="f" * 40,
            imports=[{"path": imported, "max_lines": 80}],
        )
        self.assertEqual(calls, [OTHER, imported])


if __name__ == "__main__":
    unittest.main()
