"""Do not lose explicit attribute-binding requests after showing their uses."""
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import kimi_scout as scout
from kimi_scout_context import PublicContext, _git_blob_id
from kimi_scout_research import ResearchProducer
from scout_symbol_references import reference_requests


class AttributeReferenceTargetsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo, self.pin, self.path = "a/b", "a" * 40, "pkg/config.py"
        self.url = f"https://raw.githubusercontent.com/{self.repo}/{self.pin}/{self.path}"
        self.raw = (
            'raise RuntimeError("Never execute public source")\n'
            "class Base:\n"
            "    def select(self):\n"
            "        return self.EmbeddingMethodCls(self)\n"
            + "\n" * 100
            + "class First:\n"
            "    def __init__(self):\n"
            "        self.EmbeddingMethodCls = FirstEmbedding\n"
            + "\n" * 100
            + "class Last:\n"
            "    def __init__(self):\n"
            "        self.EmbeddingMethodCls: type = LastEmbedding\n"
        )
        data = self.raw.encode()
        self.snapshot = {"repo": self.repo, "commit": self.pin, "files": [self.path],
                         "blobs": {self.path: hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()}}
        self.packet = {"repo": self.repo, "sources": [{"url": self.url, "start_line": 1,
                       "end_line": 4, "text": "4:         return self.EmbeddingMethodCls(self)"}]}
        self.analysis = {"next_check": "references(EmbeddingMethodCls) in config.py"}

    def requests(self, **kwargs):
        return reference_requests(self.packet, self.snapshot, self.analysis,
                                  lambda *args: self.raw, **kwargs)

    def test_unseen_assignments_are_available_after_consumer_was_supplied(self):
        selected = self.requests()
        self.assertEqual(len(selected), 2)
        text = "\n".join("\n".join(self.raw.splitlines()[r["start"]-1:r["start"]+r["max_lines"]-1]) for r in selected)
        self.assertIn("self.EmbeddingMethodCls = FirstEmbedding", text)
        self.assertIn("self.EmbeddingMethodCls: type = LastEmbedding", text)
        self.assertTrue(all(r["max_lines"] <= 80 for r in selected))
        self.assertEqual(len(self.requests(limit=1)), 1)

    def test_already_supplied_targets_do_not_trigger_repeated_reads(self):
        self.packet["sources"][0].update(end_line=len(self.raw.splitlines()))
        self.assertEqual(self.requests(), [])

    def test_unqualified_local_assignments_strings_and_reflection_stay_excluded(self):
        self.raw = "\n" * 100 + (
            'note = "owner.EmbeddingMethodCls = Factory"\n'
            "EmbeddingMethodCls = Factory\n"
            'setattr(owner, "EmbeddingMethodCls", Factory)\n'
        )
        self.assertEqual(self.requests(), [])

    def test_attribute_targets_are_syntax_not_resolved_receiver_or_values(self):
        self.raw = "\n" * 100 + "if False:\n    unrelated.EmbeddingMethodCls: type\n"
        self.snapshot["blobs"][self.path] = _git_blob_id(self.raw.encode("utf-8"))
        self.analysis["next_check"] = "references(self.EmbeddingMethodCls) in config.py"
        self.assertEqual(len(self.requests()), 1)
        self.assertNotIn("requested_definition_complete", self.requests()[0])

    def test_real_producer_emits_both_cached_targets_with_no_search_or_fetch(self):
        scout.initialize(self.root)
        reader = PublicContext(self.root)
        scout.write_json(reader._cache_path("raw", [self.repo, self.pin, self.path]),
                         {"url": self.url, "text": self.raw})
        spec = {"repo": self.repo, "source_prefixes": ["pkg/"], "question": "Check selected factory",
                "followup_code_search": True}
        config = self.root / "research.json"
        config.write_text(json.dumps({"objective": "Evidence", "queue_target": 4, "repos": [spec]}))
        producer = ResearchProducer(self.root, config, context=reader)
        producer.emit("attribute-binding", spec, self.packet["sources"], "source_audit")
        with scout.connect(self.root) as db:
            parent = db.execute("SELECT id FROM jobs").fetchone()[0]
            db.execute("UPDATE jobs SET state='NEEDS_CONTEXT',result=? WHERE id=?",
                       (json.dumps({"analysis": {**self.analysis, "title": "Factory bindings", "decision": "needs_context"}}), parent))
        with (patch.object(reader, "snapshot", return_value=self.snapshot),
              patch.object(reader, "code_search_paths", side_effect=AssertionError("No search needed")),
              patch.object(reader, "duplicate_sources", return_value=[]),
              patch.object(reader, "_read", side_effect=AssertionError("No network allowed")),
              patch.object(reader, "source", wraps=reader.source) as reads):
            self.assertTrue(producer.followup(spec, {}))
        self.assertEqual(reads.call_count, 2)
        with scout.connect(self.root) as db:
            child = json.loads(db.execute("SELECT packet FROM jobs WHERE id<>?", (parent,)).fetchone()[0])
        text = "\n".join(s["text"] for s in child["sources"])
        self.assertIn("self.EmbeddingMethodCls = FirstEmbedding", text)
        self.assertIn("self.EmbeddingMethodCls: type = LastEmbedding", text)
        self.assertTrue(all(s["url"] == self.url for s in child["sources"]))


if __name__ == "__main__":
    unittest.main()
