"""Scoped reference follow-ups must distinguish a file from its shown excerpt."""

import hashlib
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from kimi_scout_research import ResearchProducer


REPO = "owner/project"
COMMIT = "a" * 40
PATH = "src/quantization/config.py"
SYMBOL = "_attention_indices"
SOURCE = '''def _attention_indices(config):
    return config.layers

def boundary_skips(config):
    indices = _attention_indices(config)
    if not indices:
        raise NotImplementedError("unknown attention layers")
    return []
'''


def blob(text):
    raw = text.encode()
    return hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()


class ScopedCachedReferenceTests(unittest.TestCase):
    def collect(self, *, text=SOURCE, cached=SOURCE, shown_end=2,
                directory="src/quantization", paths=None, extra=None,
                source_commit=COMMIT, expected_blob=None):
        raw = {PATH: text, **(extra or {})}
        lines = text.splitlines()
        previous = [{
            "url": f"https://raw.githubusercontent.com/{REPO}/{source_commit}/{PATH}",
            "text": "\n".join(f"{i+1}: {line}" for i, line in enumerate(lines[:shown_end])),
            "start_line": 1, "end_line": shown_end, "total_lines": len(lines),
        }]
        snapshot = {"commit": COMMIT, "files": list(raw),
                    "blobs": {p: blob(value) for p, value in raw.items()}}
        if expected_blob is not None:
            snapshot["blobs"][PATH] = expected_blob
        searches, reads = [], []

        class Context:
            def code_search_paths(self, repo, tree, symbol, **kwargs):
                searches.append((repo, tree["commit"], symbol, kwargs))
                return [PATH] if paths is None else paths

            def cached_source_text(self, repo, commit, path):
                return cached if path == PATH else raw.get(path)

            def source(self, repo, commit, path, *, start=1, max_lines=80, exact_hint=None):
                reads.append((path, start, max_lines))
                body = raw[path].splitlines()
                selected = body[start-1:start-1+max_lines]
                return {"url": f"https://raw.githubusercontent.com/{repo}/{commit}/{path}",
                        "start_line": start, "end_line": start+len(selected)-1,
                        "total_lines": len(body),
                        "text": "\n".join(f"{start+i}: {line}" for i, line in enumerate(selected))}

        producer = object.__new__(ResearchProducer)
        producer.context = Context()
        producer.stopped = lambda: False
        results = producer.repository_reference_sources(REPO, snapshot, previous, SYMBOL, directory)
        return results, searches, reads

    def test_supplied_definition_does_not_hide_unshown_guarded_caller(self):
        results, searches, reads = self.collect()
        self.assertEqual(len(searches), 1)
        self.assertEqual(len(reads), 1)
        self.assertEqual(len(results), 1)
        self.assertIn('raise NotImplementedError("unknown attention layers")', results[0]["text"])
        self.assertTrue(results[0]["code_search_hint"]["cached_same_file_reference"])
        self.assertIn(f"/{COMMIT}/{PATH}", results[0]["url"])
        self.assertFalse(results[0]["code_search_hint"]["coverage"]["exhaustive"])

    def test_fully_shown_reference_does_not_trigger_another_read(self):
        results, _, reads = self.collect(shown_end=len(SOURCE.splitlines()))
        self.assertEqual((results, reads), ([], []))

    def test_missing_or_changed_cache_and_missing_blob_abstain(self):
        for kwargs in ({"cached": None}, {"cached": SOURCE+"# changed\n"},
                       {"expected_blob": ""}, {"expected_blob": "b"*40}):
            with self.subTest(kwargs=kwargs):
                results, _, reads = self.collect(**kwargs)
                self.assertEqual((results, reads), ([], []))

    def test_other_directory_does_not_adopt_local_references(self):
        results, _, reads = self.collect(directory="src/other")
        self.assertEqual((results, reads), ([], []))

    def test_historical_excerpt_retains_ordinary_pinned_index_read(self):
        results, _, reads = self.collect(source_commit="b"*40)
        self.assertEqual(len(reads), 1)
        self.assertEqual(len(results), 1)
        self.assertIn(f"/{COMMIT}/{PATH}", results[0]["url"])
        self.assertNotIn("cached_same_file_reference", results[0]["code_search_hint"])

    def test_external_reference_still_has_priority_without_extra_reads(self):
        other = "src/quantization/backend.py"
        results, _, reads = self.collect(paths=[other, PATH], extra={other: f"value = {SYMBOL}(config)\n"})
        self.assertEqual(len(results), 1)
        self.assertEqual([r[0] for r in reads], [other])
        self.assertNotIn("cached_same_file_reference", results[0]["code_search_hint"])

    def test_failed_external_literal_reads_do_not_expand_budget(self):
        extra = {f"src/quantization/other{i}.py": "not_the_requested_name = 1\n" for i in range(2)}
        results, _, reads = self.collect(paths=list(extra)+[PATH], extra=extra)
        self.assertEqual(results, [])
        self.assertEqual(len(reads), 2)
        self.assertNotIn(PATH, [r[0] for r in reads])

    def test_far_apart_same_file_references_keep_two_window_limit(self):
        text = (SOURCE.split("def boundary_skips", 1)[0] + "# padding\n"*90
                + f"def first(config):\n    return {SYMBOL}(config)\n"
                + "# padding\n"*100
                + f"def last(config):\n    return {SYMBOL}(config)\n")
        results, _, reads = self.collect(text=text, cached=text)
        self.assertEqual(len(results), 2)
        self.assertEqual(len(reads), 2)
        self.assertTrue(all(r[2] == 80 for r in reads))
        self.assertIn("def first", results[0]["text"])
        self.assertIn("def last", results[1]["text"])

    def test_local_reference_scan_metadata_is_preserved_not_passed_to_reader(self):
        text = (f"def process(config):\n    {SYMBOL} = config.value\n"
                + "    # padding\n"*90 + f"    return {SYMBOL}\n")
        results, _, reads = self.collect(text=text, cached=text)
        self.assertEqual(len(results), 1)
        self.assertEqual(len(reads), 1)
        self.assertFalse(results[0]["reference_scan"]["complete"])
        self.assertEqual(results[0]["reference_scan"]["python_local_owner"], "process")


if __name__ == "__main__":
    unittest.main()
