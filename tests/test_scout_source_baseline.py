"""Offline recovery-boundary tests. No API, credentials, models or GPU."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import kimi_scout as scout
import kimi_scout_research as research
from test_kimi_scout_research import Context

BASE = "a" * 40
HEAD = "d" * 40


class BaselineContext(Context):
    def __init__(self):
        super().__init__()
        self.revision = HEAD
        self.baseline_error = None
        self.baseline_identity = BASE

    def snapshot(self, repo, ref="main"):
        if ref == BASE:
            if self.baseline_error:
                raise self.baseline_error
            return {"commit": self.baseline_identity,
                    "files": ["src/changed.py", "src/stable.py"],
                    "blobs": {"src/changed.py": "1" * 40, "src/stable.py": "2" * 40}}
        if self.revision == BASE:
            return self.snapshot(repo, BASE)
        return {"commit": self.revision,
                "files": ["src/changed.py", "src/stable.py", "src/added.py"],
                "blobs": {"src/changed.py": "3" * 40, "src/stable.py": "2" * 40,
                          "src/added.py": "4" * 40}}


class SourceBaselineTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        scout.initialize(self.root)
        self.spec = {"repo": "a/b", "source_prefixes": ["src/"],
                     "source_baseline_commit": BASE, "source_windows": 1,
                     "question": "Check supported callers"}
        self.value = {"objective": "Recovery, not a full historical replay",
                      "queue_target": 4, "repos": [self.spec]}
        self.config = self.root / "research.json"
        self.config.write_text(json.dumps(self.value), encoding="utf8")
        self.context = BaselineContext()
        self.producer = research.ResearchProducer(self.root, self.config, context=self.context)

    def packets(self):
        with scout.connect(self.root) as db:
            return [json.loads(x[0]) for x in db.execute("SELECT packet FROM jobs")]

    def drain(self, progress):
        for _ in range(10):
            if not self.producer.source_audit(self.spec, progress):
                return
        self.fail("bounded source drain did not finish")

    def test_equal_baseline_creates_no_work_and_reads_no_source(self):
        self.context.revision = BASE
        progress = {}
        self.drain(progress)
        self.assertEqual(self.packets(), [])
        self.assertEqual(self.context.calls, [])
        self.assertEqual(progress["available_sources"], 0)
        self.assertEqual(progress["baseline_excluded_sources"], 2)

    def test_only_changed_or_added_blobs_are_eligible(self):
        progress = {}
        self.drain(progress)
        self.assertEqual({x[2] for x in self.context.calls}, {"src/changed.py", "src/added.py"})
        self.assertEqual(len(self.packets()), 2)
        self.assertEqual(progress["source_baseline_commit"], BASE)
        self.assertEqual(progress["baseline_excluded_sources"], 1)

    def test_missing_baseline_fails_closed_without_source_reads(self):
        self.context.baseline_error = ValueError("unavailable baseline")
        with self.assertRaisesRegex(ValueError, "unavailable baseline"):
            self.producer.source_audit(self.spec, {})
        self.assertEqual(self.packets(), [])
        self.assertEqual(self.context.calls, [])

    def test_wrong_snapshot_identity_is_not_a_baseline(self):
        self.context.baseline_identity = "f" * 40
        with self.assertRaisesRegex(ValueError, "baseline snapshot identity"):
            self.producer.source_audit(self.spec, {})
        self.assertEqual(self.packets(), [])

    def test_absent_option_retains_existing_full_scope(self):
        self.spec.pop("source_baseline_commit")
        self.drain({})
        self.assertEqual({x[2] for x in self.context.calls},
                         {"src/changed.py", "src/stable.py", "src/added.py"})

    def test_changed_baseline_invalidates_prior_cooldown(self):
        progress = {"source_prefixes": ["src/"], "source_windows": 1,
                    "source_baseline_commit": "f" * 40, "sources_after": float("inf")}
        self.assertTrue(self.producer.source_audit(self.spec, progress))
        self.assertEqual(len(self.packets()), 1)

    def test_baseline_configuration_requires_an_immutable_sha(self):
        for value in [None, True, 7, "main", "a" * 39, "g" * 40, "A" * 40]:
            with self.subTest(value=value):
                self.value["repos"][0]["source_baseline_commit"] = value
                self.config.write_text(json.dumps(self.value), encoding="utf8")
                with self.assertRaisesRegex(ValueError, "source_baseline_commit"):
                    research.configuration(self.config)
