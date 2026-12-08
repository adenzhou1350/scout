"""Use the real pinned source reader and follow-up emitter, without a network."""
import copy
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import kimi_scout as scout
from kimi_scout_context import PublicContext
import kimi_scout_research as research

REVISION = "a" * 40
TARGET = "src/factory.py"


class CachedContext(PublicContext):
    def __init__(self, root, raw):
        super().__init__(root)
        self.raw = raw
        self.calls = []
        self.observed = []
        self.tree = {"repo": "a/b", "commit": REVISION, "files": list(raw),
                     "blobs": {p: hashlib.sha1(b"blob " + str(len(s.encode())).encode()
                                               + b"\0" + s.encode()).hexdigest()
                               for p, s in raw.items()}}
        for path, text in raw.items():
            scout.write_json(self._cache_path("raw", ["a/b", REVISION, path]), {
                "url": f"https://raw.githubusercontent.com/a/b/{REVISION}/{path}",
                "text": text,
            })

    def snapshot(self, repo, ref="main"):
        assert repo == "a/b" and ref in (REVISION, "main")
        return copy.deepcopy(self.tree)

    def source(self, repo, commit, path, **kwargs):
        self.calls.append({"path": path, **kwargs})
        result = super().source(repo, commit, path, **kwargs)
        self.observed.append(copy.deepcopy(result))
        return result

    def _read(self, *args, **kwargs):
        raise AssertionError("An offline cached test must not fetch")

    def duplicate_sources(self, *args, **kwargs):
        return []

    def observed_repository_settings(self, repo):
        return None


class ExplicitDefinitionRouteTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def run_followup(self, lines=310, request=None, drift=False, padding=0, ambiguous=False,
                     symbol='build_dispatch', cold=False, related_noise=False):
        root = self.root / str(len(list(self.root.iterdir())))
        root.mkdir()
        scout.initialize(root)
        raw = "# import-context primary\n" * 12 + f"def {symbol}(value):\n"
        raw += ("    value += 1" + " #" + " padding" * padding + "\n") * (lines - 2)
        raw += "    return value\n"
        if ambiguous:
            raw += f"def {symbol}(value):\n    return value\n"
        context = CachedContext(root, {TARGET: raw, "csrc/dispatch.h": "int dispatch();\n"})
        spec = {"repo": "a/b", "source_prefixes": ["src/"],
                "question": "Check dispatch contracts.", "followup_import_context": True}
        config = root / "config.json"
        config.write_text(json.dumps({"objective": "Evidence", "queue_target": 4, "repos": [spec]}))
        producer = research.ResearchProducer(root, config, context=context)
        primary = context.source("a/b", REVISION, TARGET, start=1, max_lines=10)
        self.assertTrue(producer.emit("root", spec, [primary], "source_audit", source_ref=REVISION))
        request = request or f"definition({symbol}) in src/factory.py"
        analysis = {"decision": "needs_context", "title": "Check dispatch",
                    "hypothesis": "Need the complete local dispatch definition.",
                    "next_check": request, "evidence": []}
        with scout.connect(root) as db:
            parent = dict(db.execute("SELECT * FROM jobs").fetchone())
            db.execute("UPDATE jobs SET state='NEEDS_CONTEXT',result=? WHERE id=?",
                       (json.dumps({"analysis": analysis}), parent["id"]))
        context.calls.clear()
        context.observed.clear()
        if cold:
            cached = context.cached_source_text
            read = context.source
            ready = False
            def cached_after_read(*args):
                return cached(*args) if ready else None
            def first_read(*args, **kwargs):
                nonlocal ready
                value = read(*args, **kwargs)
                ready = True
                return value
            context.cached_source_text = cached_after_read
            context.source = first_read
        if related_noise:
            context.duplicate_sources = lambda *args, **kwargs: [
                {'url': 'https://github.com/a/b/pull/9', 'text': 'Generic symbol hit '*100,
                 'search_exhaustive': False},
            ]
        if drift:
            original = context.cached_source_text
            context.cached_source_text = lambda *args: (original(*args) or "") + "# drift\n"
        with patch.object(producer, "stopped", return_value=False):
            self.assertTrue(producer.followup(spec, {}))
        with scout.connect(root) as db:
            rows = [dict(row) for row in db.execute("SELECT * FROM jobs ORDER BY created")]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["packet"], parent["packet"])
        packet = json.loads(rows[1]["packet"])
        self.assertLessEqual(len(scout.build_prompt(scout.dumps(packet)).encode()), scout.MAX_INPUT_BYTES)
        self.assertLessEqual(len(context.calls), 2)
        self.observed = context.observed
        self.context = context
        return context.calls, packet

    def test_newly_available_long_definition_uses_spare_slot_for_its_actual_tail(self):
        calls, packet = self.run_followup(lines=228, cold=True)
        self.assertEqual([c['path'] for c in calls], [TARGET, TARGET])
        fragments = [s for s in packet['sources'] if s.get('requested_definition')]
        self.assertEqual(len(fragments), 2)
        self.assertEqual(fragments[1]['start_line'], fragments[0]['end_line']+1)
        self.assertEqual(fragments[1]['end_line'], fragments[0]['requested_definition']['end_line'])
        self.assertTrue(all(not s['requested_definition_complete'] for s in fragments))
        raw = self.context.raw[TARGET].splitlines()
        for source in fragments:
            expected = [f'{i}: {raw[i-1]}' for i in range(source['start_line'], source['end_line']+1)]
            self.assertEqual(source['text'].splitlines(), expected)

    def test_requested_two_window_body_defers_generic_related_search(self):
        calls, packet = self.run_followup(lines=228, cold=True, related_noise=True)
        self.assertEqual([c['path'] for c in calls], [TARGET, TARGET])
        self.assertFalse(any(s['url']=='https://github.com/a/b/pull/9' for s in packet['sources']))
        self.assertIn('generic_search_deferred', packet['issue_pr_lookup'])

    def test_long_cached_local_definition_uses_both_slots_for_contiguous_fragments(self):
        calls, packet = self.run_followup()
        self.assertEqual([c["path"] for c in calls], [TARGET, TARGET])
        fresh = packet["sources"][1:]
        self.assertEqual(len(fresh), 2)
        self.assertEqual(fresh[1]["start_line"], fresh[0]["end_line"] + 1)
        self.assertTrue(all(s["requested_definition"]["name"] == "build_dispatch" for s in fresh))
        self.assertTrue(all(s["requested_definition_complete"] is False for s in fresh))
        self.assertNotIn("start", calls[0])

    def test_short_definition_does_not_fill_a_spare_slot_with_unrelated_code(self):
        calls, packet = self.run_followup(lines=5)
        self.assertEqual([c["path"] for c in calls], [TARGET])
        self.assertTrue(packet["sources"][1]["requested_definition_complete"])

    def test_capitalized_factory_preserves_two_contiguous_definition_reads(self):
        calls, packet = self.run_followup(symbol='FusedMoEFactory')
        self.assertEqual([c['path'] for c in calls], [TARGET, TARGET])
        first, tail = packet['sources'][1:]
        self.assertEqual(tail['start_line'], first['end_line'] + 1)
        self.assertTrue(all(s['requested_definition']['name'] == 'FusedMoEFactory'
                            and s['requested_definition_complete'] is False
                            for s in [first, tail]))

    def test_short_capitalized_factory_omits_an_unrelated_optional_read(self):
        calls, packet = self.run_followup(lines=5, symbol='FusedMoEFactory')
        self.assertEqual([c['path'] for c in calls], [TARGET])
        self.assertTrue(packet['sources'][1]['requested_definition_complete'])

    def test_drifted_cache_does_not_gain_a_definition_fragment_route(self):
        calls, packet = self.run_followup(drift=True)
        self.assertTrue(all("definition_fragment" not in c for c in calls))
        self.assertFalse(any(s.get("requested_definition_complete") is False
                             for s in packet["sources"]))

    def test_character_clipping_continues_after_actual_reader_end(self):
        calls, packet = self.run_followup(padding=20)
        self.assertEqual([c["path"] for c in calls], [TARGET, TARGET])
        first, second = packet["sources"][1:]
        self.assertLess(first["end_line"] - first["start_line"] + 1, 120)
        self.assertEqual(calls[1]["start"], self.observed[0]["end_line"] + 1)
        self.assertEqual(second["start_line"], calls[1]["start"])
        # Preserve the first read while a later contiguous fragment is present.
        # Trim the tail, not a hole between the two delivered fragments.
        self.assertEqual(first['text'], self.observed[0]['text'])
        self.assertEqual(second['start_line'], first['end_line'] + 1)
        self.assertEqual(second['text'].splitlines(),
                         self.observed[1]['text'].splitlines()[:len(second['text'].splitlines())])
        self.assertTrue(all(s["requested_definition_complete"] is False
                            for s in packet["sources"][1:]))

    def test_tight_budget_drops_later_fragment_before_clipping_its_prefix(self):
        with patch.object(scout, 'MAX_INPUT_BYTES', 16000):
            calls, packet = self.run_followup(padding=20)
        self.assertEqual([c['path'] for c in calls], [TARGET, TARGET])
        fragments = [s for s in packet['sources'] if s.get('requested_definition')]
        self.assertEqual(len(fragments), 1)
        self.assertEqual(fragments[0]['start_line'], self.observed[0]['start_line'])
        self.assertLessEqual(fragments[0]['end_line'], self.observed[0]['end_line'])
        self.assertFalse(fragments[0]['requested_definition_complete'])

    def test_ambiguous_declarations_are_not_promoted_to_fragments(self):
        calls, packet = self.run_followup(ambiguous=True)
        self.assertTrue(all("definition_fragment" not in c for c in calls))
        self.assertFalse(any("requested_definition" in s for s in packet["sources"]))

    def test_mixed_reference_request_keeps_existing_resolution(self):
        calls, packet = self.run_followup(
            request="definition(build_dispatch) and references(value) in src/factory.py",
        )
        self.assertTrue(all("definition_fragment" not in c for c in calls))
        self.assertFalse(any("requested_definition" in s for s in packet["sources"]))


if __name__ == "__main__":
    unittest.main()
