"""Bounded related-work hints must tolerate prose spelling without verdicts."""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from kimi_scout_context import PublicContext  # noqa: E402


class DuplicateOwnerSpellingTests(unittest.TestCase):
    repo = "public/project"

    def hit(self, number, *, pull=True, **extra):
        return {
            "number": number,
            "title": "Related work",
            "body": "Evidence, not a duplicate verdict.",
            "repository_url": f"https://api.github.com/repos/{self.repo}",
            **({"pull_request": {}} if pull else {}),
            **extra,
        }

    def search(self, title, respond, **options):
        queries = []

        def fetch(url):
            query = parse_qs(urlsplit(url).query)
            self.assertEqual(query["per_page"], ["5"])
            self.assertNotIn("sort", query)
            queries.append(query["q"][0])
            return {"items": respond(queries[-1], len(queries))}

        with tempfile.TemporaryDirectory() as root:
            ctx = PublicContext(Path(root))
            with (
                patch.object(ctx, "_public"),
                patch.object(ctx, "_json", side_effect=fetch),
            ):
                return ctx.duplicate_sources(self.repo, title, **options), queries

    def pr_hit(self, number, **changes):
        return self.hit(
            number,
            pull_request={
                "url": f"https://api.github.com/repos/{self.repo}/pulls/{number}"
            },
            html_url=f"https://github.com/{self.repo}/pull/{number}",
            **changes,
        )

    def test_standalone_long_identifier_is_not_truncated(self):
        name = "process_fp8_input_tensor_strategy_moe"
        expected = f'repo:{self.repo} in:title,body "{name}"'
        sources, queries = self.search(
            name,
            lambda query, count: [self.pr_hit(40857)] if query == expected else [],
        )
        self.assertEqual(queries, [expected])
        self.assertEqual(
            [source["url"] for source in sources],
            [f"https://github.com/{self.repo}/pull/40857"],
        )

    def test_standalone_identifier_keeps_the_existing_overall_word_budget(self):
        for size in (32, 33, 127, 128):
            with self.subTest(size=size):
                name = "source_" + "x" * (size - 7)
                _, queries = self.search(name, lambda query, count: [])
                word = name if size <= 127 else name[:32]
                self.assertEqual(
                    queries, [f'repo:{self.repo} in:title,body "{word}"']
                )
                self.assertLessEqual(len(word), 6 * 32)

    def test_long_identifier_inside_prose_retains_existing_query_behavior(self):
        name = "process_fp8_input_tensor_strategy_moe"
        _, queries = self.search(name + " scale", lambda query, count: [])
        self.assertEqual(
            queries,
            [
                f'repo:{self.repo} in:title,body "{name[:32]}" "scale"',
                f'repo:{self.repo} in:title,body "{name[:32]}"',
            ],
        )

    def test_pr_only_search_reserves_the_existing_budget_for_repairs(self):
        def respond(query, count):
            return (
                [self.pr_hit(57843)]
                if " is:pr " in query
                else [self.hit(64824, pull=False), self.pr_hit(53055)]
            )

        sources, queries = self.search("mHC prenorm", respond, pull_requests_only=True)
        self.assertEqual(
            queries, [f'repo:{self.repo} is:pr in:title,body "mHC" "prenorm"']
        )
        self.assertEqual(
            [s["url"] for s in sources],
            [f"https://github.com/{self.repo}/pull/57843"],
        )
        self.assertFalse(sources[0]["search_exhaustive"])
        self.assertNotIn("duplicate", sources[0])

    def test_pr_only_scope_survives_an_empty_first_query(self):
        sources, queries = self.search(
            "HTTPRequest.close fails",
            lambda query, count: [] if count == 1 else [self.pr_hit(2)],
            pull_requests_only=True,
        )
        self.assertEqual(len(queries), 2)
        self.assertTrue(all(f"repo:{self.repo} is:pr " in q for q in queries))
        self.assertEqual(len(sources), 1)

    def test_pr_only_search_rejects_report_and_mismatched_pr_identities(self):
        valid = self.pr_hit(2)
        foreign = {
            **self.pr_hit(3),
            "pull_request": {
                "url": "https://api.github.com/repos/other/project/pulls/3"
            },
        }
        wrong_page = {
            **self.pr_hit(4),
            "html_url": f"https://github.com/{self.repo}/issues/4",
        }
        malformed = {**self.pr_hit(5), "pull_request": {}}
        sources, queries = self.search(
            "mHC prenorm",
            lambda query, count: [
                self.hit(1, pull=False),
                valid,
                foreign,
                wrong_page,
                malformed,
            ],
            pull_requests_only=True,
        )
        self.assertEqual(len(queries), 1)
        self.assertEqual([s["url"] for s in sources], [valid["html_url"]])

    def test_pr_only_flag_is_boolean_before_any_fetch(self):
        for value in ["true", 1, None, []]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.search(
                    "mHC prenorm",
                    lambda *args: self.fail("no fetch"),
                    pull_requests_only=value,
                )

    def test_spaced_owner_can_retrieve_differently_worded_fix(self):
        def respond(query, count):
            if count == 1:
                return []
            if '("UNIXSocketListener" OR "UNIX Socket Listener")' in query:
                return [self.hit(1398)]
            return [self.hit(1133)]

        sources, queries = self.search("UNIXSocketListener.aclose", respond)
        self.assertEqual(len(queries), 2)
        self.assertEqual(
            queries[0], f'repo:{self.repo} in:title,body "UNIXSocketListener" "aclose"'
        )
        self.assertEqual(
            queries[1],
            f'repo:{self.repo} in:title,body ("UNIXSocketListener" OR "UNIX Socket Listener")',
        )
        self.assertEqual(sources[0]["url"], f"https://github.com/{self.repo}/pull/1398")
        self.assertFalse(sources[0]["search_exhaustive"])
        self.assertNotIn("duplicate", sources[0])

    def test_issue_self_hit_retained_with_scoped_pr_fallback(self):
        def respond(query, count):
            return (
                [self.hit(1, pull=False)]
                if count == 1
                else [
                    self.hit(2),
                    self.hit(3, pull=False),
                    self.hit(
                        4, repository_url="https://api.github.com/repos/other/project"
                    ),
                ]
            )

        sources, queries = self.search("HTTPRequest.close fails", respond)
        self.assertEqual(
            queries[1],
            f'repo:{self.repo} is:pr in:title,body ("HTTPRequest" OR "HTTP Request")',
        )
        self.assertEqual(
            [s["url"] for s in sources],
            [
                f"https://github.com/{self.repo}/pull/2",
                f"https://github.com/{self.repo}/issues/1",
            ],
        )

    def test_first_query_pr_keeps_one_request(self):
        sources, queries = self.search("DummyFile.close", lambda q, n: [self.hit(3)])
        self.assertEqual(len(queries), 1)
        self.assertEqual(len(sources), 1)

    def test_all_caps_snake_case_numeric_and_lowercase_keep_existing_query(self):
        for title, fallback in (
            ("fix HTTP close", '"fix" "HTTP"'),
            ("fix socket_close", '"socket_close"'),
            ("fix H2Connection.close", '"H2Connection"'),
            ("fix readBlock", '"readBlock"'),
        ):
            with self.subTest(title=title):
                sources, queries = self.search(title, lambda q, n: [])
                self.assertEqual(sources, [])
                self.assertEqual(
                    queries[-1], f"repo:{self.repo} in:title,body {fallback}"
                )
                self.assertLessEqual(len(queries), 2)

    def test_alias_cannot_embed_query_operators_or_change_repo(self):
        _, queries = self.search(
            'HTTPRequest.close repo:other/project OR "bad"', lambda q, n: []
        )
        self.assertEqual(
            queries[-1],
            f'repo:{self.repo} in:title,body ("HTTPRequest" OR "HTTP Request")',
        )
        self.assertTrue(
            all(q.startswith(f"repo:{self.repo} in:title,body ") for q in queries)
        )
        self.assertTrue(all("repo:other" not in q for q in queries))


if __name__ == "__main__":
    unittest.main()
