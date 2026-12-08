"""Cross-file intake controls; offline, no provider or native execution."""

from copy import deepcopy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import kimi_scout as scout
import kimi_scout_research as research
from scout_contract_cases import MAX_CONTRACT_CASES


def case():
    return {"id": "weights-dispatch", "question": "Trace weights through the supported caller.",
            "sources": [
                {"role": "producer", "path": "src/weights.py", "definition": "Weights.load", "max_lines": 80},
                {"role": "caller", "path": "models/model.py", "definition": "Model.forward", "max_lines": 80},
                {"role": "consumer", "path": "src/kernel.py", "definition": "Kernel.apply", "max_lines": 80},
                {"role": "test", "path": "tests/test_model.py", "definition": "test_forward", "max_lines": 80},
            ]}


class Context:
    def __init__(self):
        self.commit = "a" * 40
        self.blobs = {s["path"]: str(i + 1) * 40 for i, s in enumerate(case()["sources"])}
        self.visible = "unchanged implementation"
        self.calls = []
        self.duplicate_queries = []
        self.missing = None

    def snapshot(self, repo, ref="main"):
        return {"commit": self.commit, "files": list(self.blobs), "blobs": dict(self.blobs)}

    def source(self, repo, commit, path, *, request_hints, max_lines):
        self.calls.append((repo, commit, path, request_hints, max_lines))
        name = request_hints.removeprefix("definition(").removesuffix(")").rsplit(".", 1)[-1]
        result = {"url": f"https://raw.githubusercontent.com/{repo}/{commit}/{path}",
                  "text": f"1: def {name}():\n2:     {self.visible}",
                  "start_line": 1, "end_line": 2, "total_lines": 2,
                  "requested_definition_complete": True}
        if path != self.missing:
            result["requested_definition"] = {"name": name, "start_line": 1, "end_line": 2}
        return result

    def duplicate_sources(self, repo, title):
        self.duplicate_queries.append((repo, title))
        return []


class ContractCasesTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        scout.initialize(self.root)
        self.spec = {"repo": "a/b", "source_prefixes": ["src/"],
                     "question": "Review actual supported contracts.", "contract_cases": [case()]}
        self.value = {"objective": "Independent evidence", "queue_target": 4, "repos": [self.spec]}
        self.path = self.root / "config.json"
        self.path.write_text(json.dumps(self.value), encoding="utf-8")
        self.context = Context()
        self.producer = research.ResearchProducer(self.root, self.path, context=self.context)

    def jobs(self):
        with scout.connect(self.root) as db:
            return list(db.execute("SELECT * FROM jobs ORDER BY created"))

    def test_opt_in_bundle_includes_dependencies_and_retains_ordinary_discovery_stage(self):
        progress = {}
        self.assertTrue(self.producer.contract_audit(self.spec, progress))
        packet = json.loads(self.jobs()[0]["packet"])
        self.assertEqual(len(packet["sources"]), 4)
        self.assertEqual(packet["research"]["stage"], "source_audit")
        self.assertEqual(packet["research"]["frontier"]["contract_case"], "weights-dispatch")
        self.assertIn("not proof of runtime binding", packet["question"])
        self.assertEqual({c[1] for c in self.context.calls}, {self.context.commit})

    def test_unrelated_commit_question_and_id_changes_do_not_repeat_work(self):
        self.assertTrue(self.producer.contract_audit(self.spec, {}))
        self.context.commit = "f" * 40
        changed = deepcopy(self.spec)
        changed["contract_cases"][0].update(id="renamed", question="A differently worded task.")
        resumed = research.ResearchProducer(self.root, self.path, context=self.context)
        self.assertFalse(resumed.contract_audit(changed, {}))
        self.assertEqual(len(self.jobs()), 1)
        self.assertEqual(len(self.context.calls), 4)

    def test_generated_id_uses_a_visible_definition_for_related_work(self):
        spec = deepcopy(self.spec)
        spec['contract_cases'][0]['id'] = 'import-chain-0123456789abcdef'
        self.assertTrue(self.producer.contract_audit(spec, {}))
        self.assertEqual(self.context.duplicate_queries, [('a/b', 'Weights.load')])

    def test_same_terminal_name_in_other_sources_cannot_restore_hash_query(self):
        spec = deepcopy(self.spec)
        item = spec['contract_cases'][0]
        item['id'] = 'import-chain-0123456789abcdef'
        item['sources'][2]['definition'] = 'Other.load'
        self.assertTrue(self.producer.contract_audit(spec, {}))
        self.assertEqual(self.context.duplicate_queries, [('a/b', 'Weights.load')])

    def test_search_deferral_preserves_case_and_resumes_without_failed_job(self):
        from scout_github_search_cache import SearchDeferred
        progress = {}
        with patch.object(self.producer, 'followup', return_value=False), \
                patch.object(self.producer, 'issue', return_value=False), \
                patch.object(self.producer, 'source_audit', return_value=False), \
                patch.object(self.context, 'duplicate_sources',
                             side_effect=SearchDeferred(12345, 'search_pacing')):
            self.assertIsNone(self.producer.refill(self.spec, progress, 0))
        self.assertEqual(progress['search_wait']['reason'], 'search_pacing')
        self.assertEqual(self.jobs(), [])
        with patch.object(self.producer, 'followup', return_value=False), \
                patch.object(self.producer, 'issue', return_value=False), \
                patch.object(self.producer, 'source_audit', return_value=False):
            self.assertTrue(self.producer.refill(self.spec, progress, 0))
        self.assertNotIn('search_wait', progress)
        self.assertEqual(len(self.jobs()), 1)

    def test_changed_dependency_and_visible_source_reopens_unchanged_primary(self):
        self.assertTrue(self.producer.contract_audit(self.spec, {}))
        self.context.blobs["models/model.py"] = "f" * 40
        self.context.visible = "different supported caller"
        self.assertTrue(self.producer.contract_audit(self.spec, {}))
        self.assertEqual(len(self.jobs()), 2)

    def test_dependency_change_outside_delivered_text_does_not_buy_another_call(self):
        self.assertTrue(self.producer.contract_audit(self.spec, {}))
        self.context.blobs["models/model.py"] = "f" * 40
        self.assertFalse(self.producer.contract_audit(self.spec, {}))
        self.assertEqual(len(self.jobs()), 1)

    def test_missing_declaration_is_not_submitted_or_retried_until_its_inputs_change(self):
        self.context.missing = "models/model.py"
        progress = {}
        self.assertFalse(self.producer.contract_audit(self.spec, progress))
        self.assertFalse(self.producer.contract_audit(self.spec, progress))
        self.assertEqual(len(self.context.calls), 2)
        self.assertEqual(self.jobs(), [])
        self.context.blobs["models/model.py"] = "f" * 40
        self.context.missing = None
        self.assertTrue(self.producer.contract_audit(self.spec, progress))
        self.assertEqual(progress["contract_case_waits"], {})

    def test_missing_path_retains_unknown_and_reopens_when_source_arrives(self):
        blob = self.context.blobs.pop("models/model.py")
        progress = {}
        self.assertFalse(self.producer.contract_audit(self.spec, progress))
        self.assertEqual(self.context.calls, [])
        self.assertEqual(progress["contract_case_waits"]["weights-dispatch"]["reason"], "source_absent")
        self.context.blobs["models/model.py"] = blob
        self.assertTrue(self.producer.contract_audit(self.spec, progress))

    def test_queue_capacity_deferral_does_not_consume_investigation(self):
        for i in range(4):
            scout.enqueue(self.root, {"name": str(i), "sources": [{
                "url": "https://github.com/a/b/issues/1", "text": str(i)}]})
        with self.assertRaises(research.QueueFull):
            self.producer.contract_audit(self.spec, {})
        with scout.connect(self.root) as db:
            db.execute("UPDATE jobs SET state='NO_LEAD'")
        self.assertTrue(self.producer.contract_audit(self.spec, {}))

    def test_incomplete_required_definition_waits_without_buying_a_call(self):
        original = self.context.source

        def partial(*args, **kwargs):
            source = original(*args, **kwargs)
            source['requested_definition_complete'] = False
            return source

        self.context.source = partial
        progress = {}
        self.assertFalse(self.producer.contract_audit(self.spec, progress))
        self.assertEqual(progress['contract_case_waits']['weights-dispatch']['reason'],
                         'incomplete_contract_packet')
        count = len(self.context.calls)
        self.assertFalse(self.producer.contract_audit(self.spec, progress))
        self.assertEqual(len(self.context.calls), count)
        self.assertEqual(self.jobs(), [])

    def test_packing_cannot_turn_complete_contract_into_partial_paid_task(self):
        self.context.visible = 'large complete required body ' * 1600
        progress = {}
        self.assertFalse(self.producer.contract_audit(self.spec, progress))
        self.assertEqual(progress['contract_case_waits']['weights-dispatch']['reason'],
                         'incomplete_contract_packet')
        self.assertEqual(self.jobs(), [])
        # Deferred, not consumed as seen: new selected inputs can reopen it.
        self.context.visible = 'short complete required body'
        self.context.blobs['src/kernel.py'] = 'f'*40
        self.assertTrue(self.producer.contract_audit(self.spec, progress))

    def test_ordinary_partial_source_audit_keeps_its_existing_behavior(self):
        self.context.visible = 'ordinary long source window ' * 1600
        sources = [self.context.source('a/b', self.context.commit, s['path'],
                    request_hints=f"definition({s['definition']})", max_lines=80)
                   for s in case()['sources']]
        self.assertTrue(self.producer.emit('ordinary', self.spec, sources, 'source_audit'))
        packet = json.loads(self.jobs()[0]['packet'])
        self.assertTrue(any(s.get('requested_definition_complete') is False
                            for s in packet['sources']))

    def test_refill_can_supply_contract_work_when_other_frontiers_are_dry(self):
        with patch.object(self.producer, "followup", return_value=False), \
                patch.object(self.producer, "issue", return_value=False), \
                patch.object(self.producer, "source_audit", return_value=False):
            self.assertTrue(self.producer.refill(self.spec, {}, 0, batch_size=2))
        self.assertEqual(len(self.jobs()), 1)

    def test_default_scope_does_not_schedule_contract_method(self):
        spec = {k: v for k, v in self.spec.items() if k != "contract_cases"}
        with patch.object(self.producer, "followup", return_value=False), \
                patch.object(self.producer, "issue", return_value=False), \
                patch.object(self.producer, "source_audit", return_value=False), \
                patch.object(self.producer, "contract_audit") as extra:
            self.assertFalse(self.producer.refill(spec, {}, 0))
        extra.assert_not_called()

    def test_catalog_capacity_is_independent_of_pending_queue_capacity(self):
        value = deepcopy(self.value)
        cases = []
        for i in range(MAX_CONTRACT_CASES):
            item = case()
            item["id"] = f"reviewed-chain-{i}"
            # Distinct dependency selections, not renamed identical work.
            item["sources"][1]["definition"] = f"Model.forward_{i}"
            cases.append(item)
        value["repos"][0]["contract_cases"] = cases
        self.path.write_text(json.dumps(value), encoding="utf-8")
        configured = research.configuration(self.path)
        self.assertEqual(len(configured["repos"][0]["contract_cases"]), MAX_CONTRACT_CASES)
        self.assertEqual(configured["queue_target"], 4)
        producer = research.ResearchProducer(self.root, self.path, context=self.context)
        for _ in range(4):
            self.assertTrue(producer.contract_audit(configured["repos"][0], {}))
        with self.assertRaises(research.QueueFull):
            producer.contract_audit(configured["repos"][0], {})
        self.assertEqual(len(self.jobs()), 4)
        value["repos"][0]["contract_cases"].append({**case(), "id": "overflow"})
        self.path.write_text(json.dumps(value), encoding="utf-8")
        with self.assertRaises(ValueError):
            research.configuration(self.path)

    def test_configuration_rejects_ambiguous_unsafe_or_out_of_scope_cases(self):
        bad = []
        for change in (
            lambda c: c.update(id="../task"),
            lambda c: c["sources"][0].update(path="other/module.py"),
            lambda c: c["sources"][1].update(path="../model.py"),
            lambda c: c["sources"][1].update(definition="exec('x')"),
            lambda c: c["sources"][1].update(role=[]),
            lambda c: c["sources"][1].update(max_lines=True),
            lambda c: c["sources"][1].update(role="consumer"),
            lambda c: c["sources"][3].update(role="consumer"),
        ):
            value = case()
            change(value)
            bad.append([value])
        bad.append([case(), case()])
        for cases in bad:
            with self.subTest(cases=cases):
                value = deepcopy(self.value)
                value["repos"][0]["contract_cases"] = cases
                self.path.write_text(json.dumps(value), encoding="utf-8")
                with self.assertRaises(ValueError):
                    research.configuration(self.path)


if __name__ == "__main__":
    unittest.main()
