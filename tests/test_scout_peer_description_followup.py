"""Observed author scope survives source hops without network or larger budgets."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import kimi_scout as scout
import kimi_scout_research as research
from scout_peer_source import inherited_peer_description
from test_kimi_scout_research import Context

HEAD = "d" * 40
OWNER = {"number": 42, "author_login": "author"}
URL = "https://github.com/a/b/pull/42"


class PeerDescriptionFollowupTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        scout.initialize(self.root)
        self.spec = {"repo": "a/b", "source_prefixes": ["src/"],
                     "question": "Trace supported callers, not unsupported combinations."}
        config = self.root / "config.json"
        config.write_text(json.dumps({"objective": "Exact-source review",
                                      "queue_target": 8, "repos": [self.spec]}))
        self.context = Context()
        self.producer = research.ResearchProducer(self.root, config, context=self.context)
        text = "Linear-only support\n" + "context " * 130 + "\nMoE experts explicitly reject."
        self.description = {
            "url": URL, "text": text, "observed_author_login": "author",
            "observed_report_kind": "pull_request", "observed_head_commit": HEAD,
            "description_content_sha256": hashlib.sha256(text.encode()).hexdigest(),
            "description_scope": "Author claims, not independently verified.",
        }

    def source(self, name="entry", text="return value"):
        return {"url": f"https://raw.githubusercontent.com/a/b/{HEAD}/src/{name}.py",
                "text": text}

    def latest(self):
        with scout.connect(self.root) as db:
            row = db.execute("SELECT id,packet FROM jobs ORDER BY created DESC,rowid DESC LIMIT 1").fetchone()
        return row["id"], json.loads(row["packet"])

    def start(self):
        self.assertTrue(self.producer.emit("root", self.spec,
            [self.source(), deepcopy(self.description)], "source_audit",
            source_ref=HEAD, peer_pr=OWNER))
        return self.latest()

    def follow(self, key, parent_id, root_id, depth, sources):
        self.assertTrue(self.producer.emit(key, self.spec, sources, "source_followup",
            parent={"id": parent_id, "root": root_id, "depth": depth,
                    "analysis": '{"title":"MoE zero points"}', "title": "MoE zero points",
                    "sources": []}))
        return self.latest()

    def assert_description(self, packet):
        reports = [s for s in packet["sources"] if s["url"] == URL]
        self.assertEqual(len(reports), 1)
        self.assertEqual(reports[0]["text"], self.description["text"])
        self.assertEqual(reports[0]["observed_head_commit"], HEAD)
        self.assertEqual(reports[0]["description_content_sha256"],
                         self.description["description_content_sha256"])
        self.assertIn("not independently verified", reports[0]["description_scope"])
        self.assertLessEqual(len((scout.SYSTEM + scout.dumps(packet)).encode()), scout.MAX_INPUT_BYTES)

    def test_two_source_hops_retain_original_description_and_replace_search_hit(self):
        root_id, root = self.start()
        child_id, child = self.follow("child", root_id, root_id, 0,
            [self.source("loader"), {"url": URL, "text": "Clipped search title"}])
        self.assertEqual(child["sources"][0]["url"], self.source("loader")["url"])
        self.assert_description(child)
        # A legacy intermediate packet may already have lost the description.
        with scout.connect(self.root) as db:
            child["sources"] = [s for s in child["sources"] if s["url"] != URL]
            db.execute("UPDATE jobs SET packet=? WHERE id=?", (scout.dumps(child), child_id))
        _, grandchild = self.follow("grandchild", child_id, root_id, 1,
            [self.source("consumer"), {"url": "https://github.com/a/b/pull/99", "text": "Other work"}])
        self.assert_description(grandchild)
        self.assertEqual(grandchild["research"]["depth"], 2)
        self.assertEqual(grandchild["research"]["root_job_id"], root_id)
        self.assertEqual(grandchild["research"]["peer_pr"], OWNER)
        self.assertEqual(self.context.calls, [])
        with scout.connect(self.root) as db:
            self.assertEqual(json.loads(db.execute("SELECT packet FROM jobs WHERE id=?", (root_id,)).fetchone()[0]), root)

    def test_packing_does_not_prefer_shrinking_the_retained_owner_contract(self):
        root_id, _ = self.start()
        _, packet = self.follow("large", root_id, root_id, 0,
            [self.source("loader", "1: code " * 1300),
             self.source("consumer", "2: code " * 1300),
             {"url": "https://github.com/a/b/pull/99", "text": "related " * 1500,
              "search_exhaustive": False}])
        self.assert_description(packet)
        self.assertEqual(packet["sources"][0]["url"], self.source("loader")["url"])

    def test_changed_root_identity_cannot_supply_another_pr_description(self):
        root_id, _ = self.start()
        child_id, child = self.follow("child", root_id, root_id, 0, [self.source("loader")])
        for field, value in [("repo", "other/repo"), ("source_ref", "e" * 40),
                             ("peer_pr", {"number": 42, "author_login": "someone"})]:
            with self.subTest(field=field), scout.connect(self.root) as db:
                root = json.loads(db.execute("SELECT packet FROM jobs WHERE id=?", (root_id,)).fetchone()[0])
                altered = deepcopy(root)
                (altered if field == "repo" else altered["research"])[field] = value
                db.execute("UPDATE jobs SET packet=? WHERE id=?", (scout.dumps(altered), root_id))
                db.commit()
                _, packet = self.follow("foreign-" + field, child_id, root_id, 1, [self.source("consumer-" + field)])
                self.assertFalse(any(s.get("observed_report_kind") == "pull_request" for s in packet["sources"]))
                db.execute("UPDATE jobs SET packet=? WHERE id=?", (scout.dumps(root), root_id))

    def test_current_observed_description_is_not_replaced_with_older_prose(self):
        root_id, _ = self.start()
        current = deepcopy(self.description)
        current["text"] = "Updated author scope, observed with the same head."
        current["description_content_sha256"] = hashlib.sha256(current["text"].encode()).hexdigest()
        _, packet = self.follow("current", root_id, root_id, 0,
                                [self.source("loader"), current])
        self.assertEqual(next(s for s in packet["sources"] if s["url"] == URL), current)

    def test_unbound_or_ambiguous_description_is_not_adopted(self):
        _, packet = self.start()
        for key, value in [("observed_head_commit", "e" * 40),
                           ("observed_author_login", "other"),
                           ("observed_report_kind", "issue"),
                           ("description_content_sha256", "not-a-hash"),
                           ("text", "x" * 1601)]:
            with self.subTest(key=key):
                bad = deepcopy(packet)
                bad["sources"][-1][key] = value
                self.assertIsNone(inherited_peer_description(bad, "a/b", OWNER, HEAD))
        bad = deepcopy(packet)
        bad["sources"].append(deepcopy(bad["sources"][-1]))
        self.assertIsNone(inherited_peer_description(bad, "a/b", OWNER, HEAD))

    def test_retention_flag_is_not_fresh_evidence_or_larger_followup_budget(self):
        _, packet = self.start()
        description = inherited_peer_description(packet, "a/b", OWNER, HEAD)
        self.assertEqual(research.retrieval_identity(description),
                         research.retrieval_identity(self.description))
        self.assertEqual(research.evidence_fingerprint("a/b", "source_followup", [description]),
                         research.evidence_fingerprint("a/b", "source_followup", [self.description]))


if __name__ == "__main__":
    unittest.main()
