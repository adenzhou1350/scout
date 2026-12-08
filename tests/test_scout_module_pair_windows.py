"""Real producer/reader retains both explicit module bodies in two reads."""
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import kimi_scout as scout
from kimi_scout_context import PublicContext
from kimi_scout_research import ResearchProducer


class ModulePairProducerTests(unittest.TestCase):
    def test_both_complete_functions_survive_final_packet_packing(self):
        raw = ("raise AssertionError('source must never execute')\n"
               "def prepare_details_resume():\n    return 'append'\n\n"
               "def evaluate_closed_tool_grep():\n" + "    # intermediate work\n" * 98
               + "    return 'final overwrite'\n")
        path, pin, repo = "src/evaluator.py", "a" * 40, "public/project"
        url = f"https://raw.githubusercontent.com/{repo}/{pin}/{path}"
        body = raw.encode()
        snapshot = dict(commit=pin, files=[path], blobs={
            path: hashlib.sha1(b"blob " + str(len(body)).encode() + b"\0" + body).hexdigest()})
        analysis = dict(decision="needs_context", title="Inspect resume write path",
            hypothesis="A prefix does not establish the final write behavior.", evidence=[],
            next_check="In evaluator.py request definition(prepare_details_resume) and definition(evaluate_closed_tool_grep)")

        class Reader(PublicContext):
            def snapshot(self, repo, ref="main"):
                return snapshot

            def cached_source_text(self, *identity):
                return raw if identity == (repo, pin, path) else None

            def _source_text(self, *args):
                return raw, "closed-offline-fixture"

            def _read(self, *args, **kwargs):
                raise AssertionError("no network, credentials or source execution")

            def duplicate_sources(self, *args, **kwargs):
                return []

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scout.initialize(root)
            config = root / "config.json"
            config.write_text(json.dumps(dict(objective="Read requested evidence", queue_target=4,
                repos=[dict(repo=repo, source_prefixes=["src/"], question="Check resume")])) )
            reader = Reader(root)
            with patch("kimi_scout_research.lesson_suggestions", return_value={"status": "NO_MATCH"}):
                producer = ResearchProducer(root, config, context=reader)
                producer.lessons = []
                spec = producer.config["repos"][0]
                self.assertTrue(producer.emit("parent", spec, [dict(url=url,
                    text="\n".join(f"{n}: {line}" for n, line in enumerate(raw.splitlines(), 1) if 5 <= n <= 30),
                    start_line=5, end_line=30, total_lines=len(raw.splitlines()), truncated=True)], "source_audit"))
                with scout.connect(root) as db:
                    db.execute("UPDATE jobs SET state='NEEDS_CONTEXT',finished=?,result=?",
                        (time.time(), json.dumps({"analysis": analysis})))
                with patch.object(reader, "source", wraps=reader.source) as reads:
                    self.assertTrue(producer.followup(spec, {}))
                self.assertEqual(reads.call_count, 2)
            with scout.connect(root) as db:
                packets = [json.loads(row[0]) for row in db.execute("SELECT packet FROM jobs")]
            child = next(p for p in packets if p.get("research", {}).get("parent_job_id"))
            shown = set(line for s in child["sources"] if s["url"] == url for line in s["text"].splitlines())
            for n, line in enumerate(raw.splitlines(), 1):
                if n in (2, 3) or n >= 5:
                    self.assertIn(f"{n}: {line}", shown)
            definitions = [s for s in child["sources"] if s.get("requested_definition_complete") is True]
            cached_definitions = [definition for source in child["sources"]
                for definition in source.get("python_edge_context", {}).get("definitions", [])
                if source["url"] == url
                and source["start_line"] <= definition["start_line"]
                and source["end_line"] >= definition["end_line"]]
            self.assertEqual({s["requested_definition"]["name"] for s in definitions}
                | {definition["qualified_name"] for definition in cached_definitions},
                {"prepare_details_resume", "evaluate_closed_tool_grep"})
            self.assertLessEqual(len((scout.SYSTEM + scout.dumps(child)).encode()), scout.MAX_INPUT_BYTES)


if __name__ == "__main__":
    unittest.main()
