"""Offline tests: no credentials, model calls, network or GPUs."""

import importlib.util
import itertools
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from concurrent.futures import ALL_COMPLETED, ThreadPoolExecutor
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "kimi_scout.py"
sys.path.insert(0, str(SCRIPT.parent))
SPEC = importlib.util.spec_from_file_location("kimi_scout", SCRIPT)
scout = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(scout)


def packet(name="one", revision="a" * 40):
    return {
        "name": name,
        "commit": revision,
        "sources": [
            {
                "url": f"https://raw.githubusercontent.com/a/b/{revision}/file.py",
                "text": "12: return values[index]",
                "truncated": False,
            }
        ],
        "question": "find a real bug, or no_lead",
    }


def result():
    return {
        "decision": "lead",
        "title": "bounds question",
        "hypothesis": "check caller",
        "baseline": "unchanged",
        "next_check": "read caller",
        "duplicate_risk": "unknown",
        "uncertainty": "not tested",
        "knowledge_suggestion": "",
        "evidence": [
            {"url": packet()["sources"][0]["url"], "quote": "return values[index]"}
        ],
    }


class ScoutTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        scout.initialize(self.root)

    def add(self, name="one"):
        return scout.enqueue(self.root, packet(name))

    def test_context_diagnostics_are_not_quotable_source(self):
        source = packet()
        notice = "These literal terminal names do not occur in the pinned file"
        source["sources"][0]["requested_identifier_absence"] = {
            "identifiers": ["missing_function"], "scope": notice
        }
        for decision in ("lead", "no_lead", "needs_context"):
            value = result()
            value["decision"] = decision
            value["evidence"][0]["quote"] = notice
            with self.subTest(decision=decision), self.assertRaises(ValueError):
                scout.validate_result(value, source)

    def test_optional_citations_can_be_omitted_without_repairing_source(self):
        for decision in ("no_lead", "needs_context"):
            value = result()
            value.update(decision=decision, evidence=[])
            with self.subTest(decision=decision):
                self.assertEqual(scout.validate_result(value, packet()), value)
        value = result()
        value["evidence"] = []
        with self.assertRaises(ValueError):
            scout.validate_result(value, packet())

    def test_prompt_abstention_example_matches_unchanged_result_contract(self):
        marker = "Example shape for an abstention (replace the text with your actual reasons):\n"
        example = scout.SYSTEM.split(marker, 1)[1].split("\nAnswer concisely", 1)[0]
        value = json.loads(example)
        self.assertEqual(value["decision"], "no_lead")
        self.assertEqual(value["evidence"], [])
        self.assertEqual(scout.validate_result(value, packet()), value)
        # The example is guidance for future calls, not repair of old answers.
        missing = {key: item for key, item in value.items() if key != "evidence"}
        with self.assertRaisesRegex(ValueError, "unexpected result fields"):
            scout.validate_result(missing, packet())
        forged = dict(value, evidence=[{
            "url": packet()["sources"][0]["url"],
            "quote": "return an invented value",
        }])
        with self.assertRaisesRegex(ValueError, "not a supplied excerpt"):
            scout.validate_result(forged, packet())

    def test_cli_help_without_workspace_pythonpath(self):
        env = dict(os.environ)
        env.pop("PYTHONPATH", None)
        completed = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "--help"],
            cwd=self.root, env=env, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("--root", completed.stdout)

    def test_runtime_storage_is_scoped_to_run_root(self):
        source = {
            "TEMP": "C:/shared-temp", "OTHER": "preserved",
            "GH_TOKEN": "private", "GITHUB_TOKEN": "also-private",
        }
        env = scout.runtime_storage_env(self.root, source)
        storage = self.root.resolve() / "runtime-storage"
        self.assertEqual(source["TEMP"], "C:/shared-temp")
        self.assertEqual(env["OTHER"], "preserved")
        self.assertNotIn("GH_TOKEN", env)
        self.assertNotIn("GITHUB_TOKEN", env)
        for key in ("TEMP", "TMP", "TMPDIR"):
            self.assertEqual(env[key], str(storage / "tmp"))
        self.assertEqual(env["UV_CACHE_DIR"], str(storage / "cache" / "uv"))
        self.assertEqual(env["XDG_CACHE_HOME"], str(storage / "cache" / "xdg"))
        self.assertEqual(env["HF_HOME"], str(storage / "cache" / "huggingface"))
        for key in ("TEMP", "UV_CACHE_DIR", "XDG_CACHE_HOME", "HF_HOME"):
            self.assertTrue(Path(env[key]).is_dir())

    def test_atomic_json_write_survives_transient_windows_read_conflict(self):
        destination = self.root / "status.json"
        replace = os.replace
        calls = 0

        def transient(source, target):
            nonlocal calls
            calls += 1
            if calls < 3:
                raise PermissionError("file is temporarily open")
            replace(source, target)

        with patch.object(scout.os, "replace", side_effect=transient):
            with patch.object(scout.time, "sleep"):
                scout.write_json(destination, {"state": "RUNNING"})
        self.assertEqual(calls, 3)
        self.assertEqual(json.loads(destination.read_text()), {"state": "RUNNING"})
        self.assertFalse(list(self.root.glob(".status.json.*.tmp")))

    def test_atomic_json_write_does_not_reuse_existing_thread_tempfile(self):
        destination = self.root / 'status.json'
        previous = self.root / f'.status.json.{os.getpid()}.{threading.get_ident()}.tmp'
        previous.write_text('previous writer', encoding='utf-8')
        scout.write_json(destination, {'state': 'RUNNING'})
        self.assertEqual(json.loads(destination.read_text()), {'state': 'RUNNING'})
        self.assertTrue(previous.is_file())
        self.assertEqual(previous.read_text(), 'previous writer')
        self.assertEqual(list(self.root.glob('.status.json.*.tmp')), [previous])

    @unittest.skipUnless(sys.platform == 'win32', 'Native Windows file-sharing contract')
    def test_atomic_json_write_avoids_a_read_locked_previous_tempfile(self):
        import ctypes
        from ctypes import wintypes

        destination = self.root / 'status.json'
        previous = self.root / f'.status.json.{os.getpid()}.{threading.get_ident()}.tmp'
        previous.write_text('previous writer', encoding='utf-8')
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.CreateFileW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        ]
        kernel.CreateFileW.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        # A lingering reader permits reads, but denies reopening for write/delete.
        handle = kernel.CreateFileW(str(previous), 0x80000000, 1, None, 3, 0x80, None)
        if handle == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        self.addCleanup(kernel.CloseHandle, handle)
        scout.write_json(destination, {'state': 'RUNNING'})
        self.assertEqual(json.loads(destination.read_text()), {'state': 'RUNNING'})
        self.assertEqual(previous.read_text(), 'previous writer')

    def test_atomic_json_write_terminal_replace_failure_preserves_destination(self):
        destination = self.root / 'status.json'
        destination.write_text('{"state":"OLD"}', encoding='utf-8')
        with patch.object(scout.os, 'replace', side_effect=PermissionError('still open')) as replace:
            with patch.object(scout.time, 'sleep'), self.assertRaises(PermissionError):
                scout.write_json(destination, {'state': 'NEW'})
        self.assertEqual(replace.call_count, 5)
        self.assertEqual(json.loads(destination.read_text()), {'state': 'OLD'})
        self.assertFalse(list(self.root.glob('.status.json.*.tmp')))

    def test_content_dedup_across_moving_revision(self):
        a = scout.enqueue(self.root, packet())
        b = scout.enqueue(self.root, packet(revision="b" * 40))
        self.assertEqual(a, b)
        self.assertEqual(len(scout.status(self.root)["jobs"]), 1)

    def test_channel_observation_is_not_new_source_evidence(self):
        original = packet()
        observed = dict(original, repository_settings={
            "pull_request_creation_policy": "collaborators_only", "observed_at": "later",
        })
        self.assertEqual(
            scout.enqueue(self.root, original), scout.enqueue(self.root, observed)
        )
        self.assertEqual(len(scout.status(self.root)["jobs"]), 1)

    def test_status_is_bounded_but_reports_total_jobs(self):
        with scout.connect(self.root) as db:
            db.executemany(
                "INSERT INTO jobs(id,name,packet,state,created) VALUES(?,?,?,?,?)",
                [(str(i), f"job-{i}", "{}", "NO_LEAD", float(i)) for i in range(3)],
            )
        current = scout.status(self.root, limit=2)
        self.assertEqual(current["total_jobs"], 3)
        self.assertEqual([row["id"] for row in current["jobs"]], ["2", "1"])
        with self.assertRaisesRegex(ValueError, "status limit"):
            scout.status(self.root, limit=0)

    def test_related_title_churn_does_not_trigger_another_call(self):
        first = packet()
        first["related_open_items_sample"] = [{"title": "incidental PR"}]
        second = dict(first, related_open_items_sample=[{"title": "other PR"}])
        self.assertEqual(
            scout.enqueue(self.root, first), scout.enqueue(self.root, second)
        )

    def test_enqueue_respects_callers_transaction_rollback(self):
        with self.assertRaises(RuntimeError):
            with scout.connect(self.root) as db:
                db.execute("BEGIN IMMEDIATE")
                scout.enqueue(self.root, packet(), db=db)
                raise RuntimeError("rollback")
        self.assertEqual(scout.status(self.root)["jobs"], [])

    def test_citation_to_supplied_related_title_is_allowed(self):
        source = packet()
        source["related_open_items_sample"] = [
            {"url": "https://github.com/a/b/pull/1", "title": "Existing fix"}
        ]
        value = result()
        value["evidence"] = [
            {"url": "https://github.com/a/b/pull/1", "quote": "Existing fix"}
        ]
        self.assertEqual(scout.validate_result(value, source), value)

    def test_quote_length_diagnostic_is_distinct_from_source_membership(self):
        source = packet()
        source["sources"][0]["text"] = "x" * 301
        for decision in ("lead", "no_lead", "needs_context"):
            value = result()
            value.update(decision=decision, evidence=[{
                "url": source["sources"][0]["url"], "quote": "x" * 301,
            }])
            original = json.loads(json.dumps(value))
            with self.subTest(decision=decision), self.assertRaisesRegex(
                ValueError, r"string of 1\.\.300 characters"
            ):
                scout.validate_result(value, source)
            self.assertEqual(value, original)
        value["evidence"][0]["quote"] = "x" * 300
        self.assertEqual(scout.validate_result(value, source), value)

    def test_evidence_diagnostics_do_not_echo_invalid_input(self):
        source = packet()
        for quote in (None, 0, [], ""):
            value = result()
            value["evidence"][0]["quote"] = quote
            with self.subTest(quote=quote), self.assertRaisesRegex(
                ValueError, r"string of 1\.\.300 characters"
            ):
                scout.validate_result(value, source)
        for quote in ("   ", "12: \n13: "):
            value = result()
            value["evidence"][0]["quote"] = quote
            with self.subTest(quote=quote), self.assertRaisesRegex(
                ValueError, "contains no source text"
            ):
                scout.validate_result(value, source)
        for url in (None, [], {"private": "data"}, "https://private.invalid/token"):
            value = result()
            value["evidence"][0]["url"] = url
            with self.subTest(url=url), self.assertRaisesRegex(
                ValueError, "^evidence URL is not a supplied source$"
            ):
                scout.validate_result(value, source)

    def test_retained_pinned_citation_aliases_keep_excerpt_validation(self):
        fixture = SCRIPT.parents[1] / "tests/fixtures/pinned-evidence-aliases-20261113.json"
        cases = json.loads(fixture.read_text(encoding="utf-8"))["cases"]
        for case in cases:
            source = packet(case["name"])
            source["sources"] = case["sources"]
            value = result()
            value.update(decision=case["decision"], evidence=case["evidence"])
            original = json.loads(json.dumps([value, source]))
            with self.subTest(case=case["name"]):
                if case["accepted"]:
                    self.assertEqual(scout.validate_result(value, source), value)
                else:
                    with self.assertRaisesRegex(ValueError, "not a supplied excerpt"):
                        scout.validate_result(value, source)
                self.assertEqual([value, source], original)

    def test_pinned_file_alias_does_not_admit_other_sources(self):
        source = packet()
        base = source["sources"][0]["url"]
        invalid = [
            base.replace("a" * 40, "b" * 40),
            base.replace("/a/b/", "/fork/b/"),
            base.replace("file.py", "File.py"),
            base.replace("file.py", "other.py"),
            base.replace("a" * 40, "main"),
            base.replace("raw.githubusercontent.com", "raw.githubusercontent.com.evil.test"),
            base.replace("https://", "https://user@"),
            base.replace(".com/", ".com:443/"),
            base + "?download=1",
            base + "#not-a-line",
            base + "#L0",
            base + "#L14-L12",
            base + "#L12%0A",
            base.replace("https://", "https:\n//") + "#L12",
        ]
        for url in invalid:
            value = result()
            value["evidence"][0]["url"] = url
            with self.subTest(url=url), self.assertRaisesRegex(
                ValueError, "^evidence URL is not a supplied source$"
            ):
                scout.validate_result(value, source)

    def test_file_alias_cannot_join_separate_supplied_windows(self):
        source = packet()
        source["sources"].append(dict(source["sources"][0], text="40: values.clear()"))
        value = result()
        value["evidence"] = [{
            "url": source["sources"][0]["url"] + "#L12-L40",
            "quote": "return values[index] values.clear()",
        }]
        with self.assertRaisesRegex(ValueError, "not a supplied excerpt"):
            scout.validate_result(value, source)

    def test_file_alias_does_not_expand_related_title_or_mutable_source(self):
        source = packet()
        source["related_open_items_sample"] = [
            {"url": "https://github.com/a/b/pull/1", "title": "Existing fix"}
        ]
        value = result()
        value["evidence"] = [{
            "url": "https://github.com/a/b/pull/1#issuecomment-1",
            "quote": "Existing fix",
        }]
        with self.assertRaisesRegex(ValueError, "not a supplied source"):
            scout.validate_result(value, source)
        source["sources"][0]["url"] = source["sources"][0]["url"].replace("a" * 40, "main")
        value = result()
        value["evidence"][0]["url"] = "https://github.com/a/b/blob/main/file.py"
        with self.assertRaisesRegex(ValueError, "not a supplied source"):
            scout.validate_result(value, source)

    def test_immutable_blob_source_can_be_cited_using_raw_alias(self):
        source = packet()
        source["sources"][0].update(
            url="https://github.com/a/b/blob/" + "a" * 40 + "/file.py",
            text="return values[index]",
        )
        value = result()
        value["evidence"][0]["url"] += "#L12"
        self.assertEqual(scout.validate_result(value, source), value)

    def test_atomic_claim_and_persistent_daily_cap(self):
        for i in range(8):
            self.add(str(i))
        with ThreadPoolExecutor(max_workers=4) as pool:
            jobs = list(
                pool.map(lambda _: scout.claim(self.root, 2, 200000, 2048), range(8))
            )
        valid = [job for job in jobs if job]
        self.assertEqual(len(valid), 2)
        self.assertEqual(len({job["id"] for job in valid}), 2)
        self.assertIsNone(scout.claim(self.root, 2, 200000, 2048))

    def test_existing_wal_initialization_does_not_change_mode_under_writer(self):
        with scout.connect(self.root) as writer:
            writer.execute("BEGIN IMMEDIATE")
            started = time.monotonic()
            scout.initialize(self.root)
            self.assertLess(time.monotonic() - started, 2)

    def test_claim_retries_transient_database_lock_without_duplicate_claim(self):
        self.add()
        original = scout._claim_once
        calls = 0

        def transient(*args):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise sqlite3.OperationalError("database is locked")
            return original(*args)

        with patch.object(scout, "_claim_once", side_effect=transient):
            with patch.object(scout.time, "sleep"):
                job = scout.claim(self.root, 0, 0, 2048)
        self.assertEqual(calls, 2)
        self.assertIsNotNone(job)
        self.assertIsNone(scout.claim(self.root, 0, 0, 2048))

    def test_lock_retry_does_not_mask_other_database_errors(self):
        def invalid():
            raise sqlite3.OperationalError("no such table: jobs")

        with self.assertRaisesRegex(sqlite3.OperationalError, "no such table"):
            scout.retry_locked(invalid)

    def test_reservation_budget_blocks_before_provider_call(self):
        self.add()
        self.assertIsNone(scout.claim(self.root, 12, 100, 2048))
        self.assertEqual(scout.status(self.root)["jobs"][0]["state"], "PENDING")

    def test_claim_observation_explains_reservation_without_source_or_new_claim(self):
        self.add()
        observation = {"stale": "value"}
        self.assertIsNone(scout.claim(self.root, 12, 100, 2048, observation=observation))
        self.assertEqual(observation["status"], "TOKEN_BUDGET")
        self.assertEqual(observation["charged_or_reserved_24h"], 0)
        self.assertEqual(observation["next_reservation"],
                         observation["input_bytes"] + 2048 + 2048)
        self.assertGreater(observation["next_reservation"], observation["limit"])
        self.assertNotIn("stale", observation)
        self.assertNotIn("return values", json.dumps(observation))
        self.assertEqual(scout.status(self.root)["jobs"][0]["state"], "PENDING")
        job = scout.claim(self.root, 0, 0, 2048, observation=observation)
        self.assertEqual(observation, {"status": "ADMITTED", "reservation": job["charge"]})
        self.assertIsNone(scout.claim(self.root, 0, 0, 2048, observation=observation))
        self.assertEqual(observation, {"status": "NO_PENDING_JOB"})

    def test_claim_observation_preserves_call_limit_and_fair_selection(self):
        self.add("one")
        self.add("two")
        observation = {}
        self.assertIsNotNone(scout.claim(self.root, 1, 0, 2048, fair_repos=True,
                                        observation=observation))
        self.assertIsNone(scout.claim(self.root, 1, 0, 2048, fair_repos=True,
                                     observation=observation))
        self.assertEqual(observation, {"status": "CALL_LIMIT", "attempted_24h": 1, "limit": 1})
        self.assertEqual(sorted(j["state"] for j in scout.status(self.root)["jobs"]),
                         ["PENDING", "RUNNING"])

    def test_explicit_zero_caps_allow_work_and_still_account(self):
        self.add()
        job = scout.claim(self.root, 0, 0, 4096)
        self.assertIsNotNone(job)
        self.assertGreater(job["charge"], 4096)

    def test_uncapped_claim_skips_history_aggregate(self):
        self.add()
        from contextlib import contextmanager

        statements = []
        real_connect = scout.connect

        @contextmanager
        def traced(root):
            with real_connect(root) as db:
                db.set_trace_callback(statements.append)
                yield db

        with patch.object(scout, "connect", traced):
            self.assertIsNotNone(scout.claim(self.root, 0, 0, 4096))
        self.assertFalse(any("SUM(charge)" in sql for sql in statements))

    def test_run_migrates_old_inbox_indexes_without_losing_jobs(self):
        self.add()
        with scout.connect(self.root) as db:
            db.execute("DROP INDEX scout_jobs_state_created")
            db.execute("DROP INDEX scout_jobs_started_charge")
        with patch.object(scout, "execute", side_effect=self.fake_execute):
            scout.run(self.run_args())
        with scout.connect(self.root) as db:
            indexes = {row[1] for row in db.execute("PRAGMA index_list(jobs)")}
            rows = list(db.execute("SELECT state FROM jobs"))
        self.assertTrue(
            {"scout_jobs_state_created", "scout_jobs_started_charge"} <= indexes
        )
        self.assertEqual([row[0] for row in rows], ["NO_LEAD"])

    def test_review_preferences_borrow_capacity_and_do_not_starve_discovery(self):
        for stage in ("source_audit", "source_followup", "reproduction_plan"):
            for i in range(7):
                value = packet(f"{stage}-{i}")
                value["research"] = {"stage": stage}
                scout.enqueue(self.root, value)
        selected = [
            json.loads(scout.claim(self.root, 0, 0, 4096, stages)["packet"])[
                "research"
            ]["stage"]
            for stages in scout.REVIEW_ROTATION * 2
        ]
        for cycle in (selected[:8], selected[8:]):
            self.assertEqual(cycle.count("source_audit"), 3)
            self.assertEqual(cycle.count("source_followup"), 3)
            self.assertEqual(cycle.count("reproduction_plan"), 2)
        # An absent role never strands other queued work.
        self.assertIsNotNone(scout.claim(self.root, 0, 0, 4096, ("absent",)))

    def test_review_preference_still_respects_atomic_cost_cap(self):
        self.add()
        self.assertIsNone(scout.claim(self.root, 0, 1, 4096, ("source_followup",)))
        self.assertEqual(scout.status(self.root)["jobs"][0]["state"], "PENDING")

    def test_fair_research_claim_spreads_live_repositories(self):
        for i in range(5):
            value = packet(f"busy-{i}")
            value["repo"] = "busy/repo"
            scout.enqueue(self.root, value)
        value = packet("quiet")
        value["repo"] = "quiet/repo"
        scout.enqueue(self.root, value)
        busy = scout.claim(self.root, 0, 0, 4096, fair_repos=True)
        self.assertEqual(json.loads(busy["packet"])["repo"], "busy/repo")
        quiet = scout.claim(self.root, 0, 0, 4096, fair_repos=True)
        self.assertEqual(json.loads(quiet["packet"])["repo"], "quiet/repo")

    def run_args(self, **changes):
        defaults = dict(
            root=self.root,
            hours=0,
            concurrency=4,
            max_jobs=0,
            token_budget=0,
            feeds=None,
            github_auth=False,
            poll_seconds=300,
            output_tokens=4096,
            timeout=30,
            error_cooldown_seconds=60,
            kimi_python=sys.executable,
            once=True,
        )
        return SimpleNamespace(**dict(defaults, **changes))

    def fake_execute(self, root, job, *unused):
        with scout.connect(root) as db:
            db.execute(
                "UPDATE jobs SET state='NO_LEAD',finished=? WHERE id=?",
                (time.time(), job["id"]),
            )
        return {"state": "NO_LEAD", "finished": time.time()}

    def test_once_token_budget_stop_does_not_report_queue_drained(self):
        self.add()
        with patch.object(scout, "execute") as execute:
            current = scout.run(self.run_args(token_budget=1024))
        execute.assert_not_called()
        self.assertEqual(current["runtime"]["attempted_this_run"], 0)
        self.assertEqual(current["jobs"][0]["state"], "PENDING")
        self.assertIn("pending work not admitted", current["runtime"]["reason"])
        admission = current["runtime"]["budget_admission"]
        self.assertEqual(admission["status"], "TOKEN_BUDGET")
        self.assertEqual(admission["limit"], 1024)
        self.assertGreater(admission["charged_or_reserved_24h"] + admission["next_reservation"], 1024)

    def test_once_memory_stop_preserves_pending_job_and_explains_admission(self):
        self.add()
        with (patch.object(scout, "available_memory_mb", return_value=1024),
              patch.object(scout, "execute") as execute):
            current = scout.run(self.run_args(min_free_memory_mb=4096))
        execute.assert_not_called()
        self.assertEqual(current["jobs"][0]["state"], "PENDING")
        self.assertTrue(current["runtime"]["memory_paused"])
        self.assertIsNone(current["runtime"]["budget_admission"])
        self.assertIn("pending work not admitted", current["runtime"]["reason"])

    def test_once_empty_queue_reports_actual_drain(self):
        with patch.object(scout, "execute") as execute:
            current = scout.run(self.run_args())
        execute.assert_not_called()
        self.assertEqual(current["jobs"], [])
        self.assertEqual(current["runtime"]["reason"], "once queue drained")

    def test_unlimited_run_drains_four_way_and_has_no_deadline(self):
        for i in range(9):
            self.add(str(i))
        with patch.object(scout, "execute", side_effect=self.fake_execute):
            current = scout.run(self.run_args())
        self.assertIsNone(current["runtime"]["deadline"])
        self.assertIsNone(current["runtime"]["daily_max_calls"])
        self.assertEqual(current["runtime"]["attempted_this_run"], 9)
        self.assertIsInstance(current["runtime"]["heartbeat_at"], float)
        self.assertIsNone(current["runtime"]["next_feed_at"])
        self.assertIsNone(current["runtime"]["cooldown_until"])
        self.assertTrue(all(job["state"] == "NO_LEAD" for job in current["jobs"]))

    def test_run_notifies_research_after_persisted_worker_completion(self):
        self.add()
        with (
            patch.object(scout, "execute", side_effect=self.fake_execute),
            patch("kimi_scout_research.ResearchProducer") as producer_class,
        ):
            scout.run(self.run_args(research="unused-test-config"))
        producer_class.return_value.notify_completion.assert_called_once()
        receipt = producer_class.return_value.notify_completion.call_args.args[0]
        self.assertEqual(receipt["state"], "NO_LEAD")
        with scout.connect(self.root) as db:
            self.assertEqual(db.execute("SELECT state FROM jobs").fetchone()[0], "NO_LEAD")

    def exercise_concurrent_workers(self, counts):
        for count in counts:
            with self.subTest(concurrency=count):
                for i in range(count):
                    self.add(f"{count}-{i}")
                barrier = threading.Barrier(count, timeout=10)

                def execute(root, job, *unused):
                    barrier.wait()
                    return self.fake_execute(root, job)

                with patch.object(scout, "execute", side_effect=execute):
                    current = scout.run(
                        self.run_args(concurrency=count, review_priority=True)
                    )
                self.assertEqual(current["runtime"]["attempted_this_run"], count)
                self.assertEqual(current["runtime"]["concurrency"], count)
                self.assertEqual(current["runtime"]["queue_policy"], "review_weighted")

    def test_eight_sixteen_and_thirty_two_workers_can_really_run_simultaneously(self):
        self.exercise_concurrent_workers((8, 16, 32))

    @unittest.skipIf(sys.platform == "win32", "64/100-way SQLite/temp I/O qualified separately on Linux")
    def test_sixty_four_and_one_hundred_workers_run_simultaneously(self):
        self.exercise_concurrent_workers((64, 100))

    def test_cli_accepts_up_to_sixteen_workers(self):
        args = [
            "--root",
            str(self.root),
            "run",
            "--kimi-python",
            sys.executable,
            "--concurrency",
            "8",
            "--review-priority",
            "--once",
        ]
        for count in (1, 8, 16):
            with self.subTest(concurrency=count):
                with patch.object(scout, "run", return_value={}) as run:
                    self.assertEqual(scout.main([*args[:6], str(count), *args[7:]]), 0)
                self.assertEqual(run.call_args.args[0].concurrency, count)
        for count in (0, 101):
            with self.subTest(concurrency=count), self.assertRaises(SystemExit):
                scout.main([*args[:6], str(count), *args[7:]])
        for count in (17, 32, 64, 100):
            with self.subTest(concurrency=count):
                invocation = [*args[:6], str(count), *args[7:]]
                with patch.object(scout, "run", return_value={}) as run:
                    self.assertEqual(scout.main(invocation), 2)
                    run.assert_not_called()
                    self.assertEqual(scout.main([
                        *invocation, "--openai-backend-config", "private-http.json"
                    ]), 0)
                    self.assertEqual(run.call_args.args[0].concurrency, count)

    def test_memory_reserve_pauses_before_claiming_work(self):
        self.add("memory-guard")
        with (
            patch.object(scout, "available_memory_mb", return_value=512),
            patch.object(scout, "execute") as execute,
        ):
            current = scout.run(self.run_args(min_free_memory_mb=1024))
        self.assertEqual(current["runtime"]["attempted_this_run"], 0)
        self.assertTrue(current["runtime"]["memory_paused"])
        self.assertEqual(current["jobs"][0]["state"], "PENDING")
        execute.assert_not_called()

    def test_worker_ram_reservation_is_applied_before_claiming(self):
        self.add("worker-reservation")
        with (
            patch.object(scout, "available_memory_mb", return_value=2063),
            patch.object(scout, "execute") as execute,
        ):
            current = scout.run(self.run_args(min_free_memory_mb=2048, worker_memory_mb=16))
        self.assertEqual(current["runtime"]["attempted_this_run"], 0)
        self.assertEqual(current["runtime"]["worker_memory_mb"], 16)
        self.assertTrue(current["runtime"]["memory_paused"])
        self.assertEqual(current["jobs"][0]["state"], "PENDING")
        execute.assert_not_called()

    def test_memory_probe_reports_a_nonnegative_value(self):
        available = scout.available_memory_mb()
        if sys.platform.startswith("linux") or sys.platform == "win32":
            self.assertIsInstance(available, int)
            self.assertGreaterEqual(available, 0)

    def test_commit_pressure_preserves_pending_job_and_physical_reading(self):
        self.add("commit-guard")
        with (
            patch.object(scout, "available_memory_mb", return_value=8192),
            patch.object(scout, "available_commit_headroom_mb", return_value=0),
            patch.object(scout, "execute") as execute,
        ):
            current = scout.run(self.run_args(min_free_memory_mb=4096))
        self.assertEqual(current["runtime"]["attempted_this_run"], 0)
        self.assertTrue(current["runtime"]["commit_paused"])
        self.assertFalse(current["runtime"]["memory_paused"])
        self.assertEqual(current["runtime"]["available_memory_mb"], 8192)
        self.assertEqual(current["jobs"][0]["state"], "PENDING")
        execute.assert_not_called()

    def test_http_commit_charge_admits_without_starting_a_local_sdk(self):
        self.add("http-commit-charge")
        with (
            patch("scout_openai_backend.BackendPool") as factory,
            patch.object(scout, "available_memory_mb", return_value=8192),
            patch.object(scout, "available_commit_headroom_mb", return_value=600),
            patch.object(scout, "execute", side_effect=self.fake_execute) as execute,
        ):
            factory.return_value.process_starts = 0
            current = scout.run(self.run_args(
                openai_backend_config=self.root / "not-read.json",
                min_free_memory_mb=4096, worker_memory_mb=32))
        self.assertEqual(current["runtime"]["attempted_this_run"], 1)
        self.assertEqual(current["runtime"]["startup_commit_mb"], 64)
        self.assertFalse(current["runtime"]["commit_paused"])
        self.assertEqual(current["jobs"][0]["state"], "NO_LEAD")
        execute.assert_called_once()
        factory.return_value.run.assert_not_called()
        factory.return_value.close.assert_called_once()

    def test_http_commit_probe_failure_preserves_pending_work(self):
        self.add("http-commit-pressure")
        for headroom in [-1, 0, 575]:
            with (
                self.subTest(headroom=headroom),
                patch("scout_openai_backend.BackendPool") as factory,
                patch.object(scout, "available_memory_mb", return_value=8192),
                patch.object(scout, "available_commit_headroom_mb", return_value=headroom),
                patch.object(scout, "execute") as execute,
            ):
                factory.return_value.process_starts = 0
                current = scout.run(self.run_args(
                    openai_backend_config=self.root / "not-read.json",
                    min_free_memory_mb=4096, worker_memory_mb=32))
            self.assertEqual(current["runtime"]["attempted_this_run"], 0)
            self.assertEqual(current["runtime"]["startup_commit_mb"], 64)
            self.assertTrue(current["runtime"]["commit_paused"])
            self.assertEqual(current["jobs"][0]["state"], "PENDING")
            execute.assert_not_called()

    def test_http_charge_does_not_override_larger_worker_reservation(self):
        self.add("http-large-worker")
        with (
            patch("scout_openai_backend.BackendPool") as factory,
            patch.object(scout, "available_memory_mb", return_value=8192),
            patch.object(scout, "available_commit_headroom_mb", return_value=639),
            patch.object(scout, "execute") as execute,
        ):
            factory.return_value.process_starts = 0
            current = scout.run(self.run_args(
                openai_backend_config=self.root / "not-read.json",
                min_free_memory_mb=4096, worker_memory_mb=128))
        self.assertTrue(current["runtime"]["commit_paused"])
        self.assertEqual(current["runtime"]["attempted_this_run"], 0)
        self.assertEqual(current["jobs"][0]["state"], "PENDING")
        execute.assert_not_called()

    def test_local_sdk_retains_conservative_commit_charge(self):
        self.add("local-sdk-commit-pressure")
        with (
            patch.object(scout, "available_memory_mb", return_value=8192),
            patch.object(scout, "available_commit_headroom_mb", return_value=600),
            patch.object(scout, "execute") as execute,
        ):
            current = scout.run(self.run_args(min_free_memory_mb=4096, worker_memory_mb=32))
        self.assertEqual(current["runtime"]["startup_commit_mb"], 256)
        self.assertTrue(current["runtime"]["commit_paused"])
        self.assertEqual(current["jobs"][0]["state"], "PENDING")
        execute.assert_not_called()

    def test_resident_sdk_retains_conservative_commit_charge(self):
        self.add("resident-sdk-commit-pressure")
        with (
            patch("kimi_scout_resident.BackendPool") as factory,
            patch.object(scout, "available_memory_mb", return_value=8192),
            patch.object(scout, "available_commit_headroom_mb", return_value=600),
            patch.object(scout, "execute") as execute,
        ):
            factory.return_value.process_starts = 0
            current = scout.run(self.run_args(resident_backend=True,
                min_free_memory_mb=4096, worker_memory_mb=32))
        self.assertEqual(current["runtime"]["startup_commit_mb"], 256)
        self.assertTrue(current["runtime"]["commit_paused"])
        self.assertEqual(current["jobs"][0]["state"], "PENDING")
        execute.assert_not_called()

    def test_remote_backend_keeps_existing_local_commit_charge(self):
        self.add("remote-commit-charge")
        with (
            patch("kimi_scout_remote.RemotePool") as factory,
            patch.object(scout, "available_memory_mb", return_value=8192),
            patch.object(scout, "available_commit_headroom_mb", return_value=600),
            patch.object(scout, "execute", side_effect=self.fake_execute) as execute,
        ):
            factory.return_value.process_starts = 0
            current = scout.run(self.run_args(remote_backend=self.root / "not-read.json",
                min_free_memory_mb=4096, worker_memory_mb=32))
        self.assertEqual(current["runtime"]["startup_commit_mb"], 64)
        self.assertFalse(current["runtime"]["commit_paused"])
        self.assertEqual(current["jobs"][0]["state"], "NO_LEAD")
        execute.assert_called_once()

    def test_commit_probe_is_rechecked_between_claims(self):
        self.add("commit-first")
        self.add("commit-second")
        values = iter((1024, 512))
        with (
            patch.object(scout, "available_memory_mb", return_value=8192),
            patch.object(
                scout, "available_commit_headroom_mb",
                side_effect=lambda: next(values, 512),
            ),
            patch.object(scout, "execute", side_effect=self.fake_execute),
        ):
            current = scout.run(self.run_args(min_free_memory_mb=4096, concurrency=16))
        self.assertEqual(current["runtime"]["attempted_this_run"], 1)
        self.assertTrue(current["runtime"]["commit_paused"])
        self.assertEqual(sum(j["state"] == "PENDING" for j in current["jobs"]), 1)

    def test_memory_reserve_admits_when_available(self):
        self.add("memory-available")
        with (
            patch.object(scout, "available_memory_mb", return_value=2048),
            patch.object(scout, "available_commit_headroom_mb", return_value=None),
            patch.object(scout, "execute", side_effect=self.fake_execute),
        ):
            current = scout.run(self.run_args(min_free_memory_mb=1024))
        self.assertEqual(current["runtime"]["attempted_this_run"], 1)
        self.assertFalse(current["runtime"]["memory_paused"])
        self.assertEqual(current["jobs"][0]["state"], "NO_LEAD")

    def test_disk_reserve_pauses_before_claiming_work(self):
        self.add("disk-guard")
        with (
            patch.object(scout, "available_disk_mb", return_value=512),
            patch.object(scout, "execute") as execute,
        ):
            current = scout.run(self.run_args(min_free_disk_mb=1024))
        self.assertEqual(current["runtime"]["attempted_this_run"], 0)
        self.assertTrue(current["runtime"]["disk_paused"])
        self.assertEqual(current["jobs"][0]["state"], "PENDING")
        execute.assert_not_called()

    def test_disk_reserve_admits_when_available(self):
        self.add("disk-available")
        with (
            patch.object(scout, "available_disk_mb", return_value=2048),
            patch.object(scout, "execute", side_effect=self.fake_execute),
        ):
            current = scout.run(self.run_args(min_free_disk_mb=1024))
        self.assertEqual(current["runtime"]["attempted_this_run"], 1)
        self.assertFalse(current["runtime"]["disk_paused"])
        self.assertEqual(current["jobs"][0]["state"], "NO_LEAD")

    def test_disk_probe_failure_fails_closed(self):
        self.add("disk-probe-failure")
        with (
            patch.object(scout.shutil, "disk_usage", side_effect=OSError),
            patch.object(scout, "execute") as execute,
        ):
            current = scout.run(self.run_args(min_free_disk_mb=1024))
        self.assertTrue(current["runtime"]["disk_paused"])
        execute.assert_not_called()

    def test_heartbeat_and_next_feed_visible_during_inflight_call(self):
        self.add()
        heartbeat_seen = threading.Event()
        snapshots = []
        original_write = scout.write_json

        def record(path, value):
            original_write(path, value)
            if path.name == "runtime.json":
                snapshots.append(dict(value))
                if value["state"] == "RUNNING" and value.get("attempted_this_run") == 1:
                    heartbeat_seen.set()

        def execute(root, job, *unused):
            self.assertTrue(heartbeat_seen.wait(2), "heartbeat blocked on model call")
            return self.fake_execute(root, job)

        with (
            patch.object(scout, "HEARTBEAT_SECONDS", 0.01),
            patch.object(scout, "write_json", side_effect=record),
            patch.object(scout, "collect"),
            patch.object(scout, "execute", side_effect=execute),
        ):
            scout.run(self.run_args(feeds=Path("unused")))
        active = [s for s in snapshots if s.get("attempted_this_run") == 1]
        self.assertGreater(active[0]["heartbeat_at"], snapshots[0]["heartbeat_at"])
        self.assertGreater(active[0]["next_feed_at"], active[0]["heartbeat_at"])
        self.assertIsNone(snapshots[-1]["next_feed_at"])

    def test_continuous_worker_resumes_after_rolling_cap(self):
        self.add("first")
        self.add("second")
        calls = []

        def execute(root, job, *unused):
            calls.append(job["id"])
            value = self.fake_execute(root, job)
            if len(calls) == 2:
                (root / "STOP").touch()
            return value

        def expire_window(_):
            with scout.connect(self.root) as db:
                db.execute(
                    "UPDATE jobs SET started=? WHERE state='NO_LEAD'",
                    (time.time() - 86401,),
                )

        with (
            patch.object(scout, "execute", side_effect=execute),
            patch.object(scout.time, "sleep", side_effect=expire_window),
        ):
            scout.run(self.run_args(max_jobs=1, concurrency=1, once=False))
        self.assertEqual(len(calls), 2)

    def test_stop_during_feed_prevents_dispatch(self):
        self.add()

        def stop(*unused):
            (self.root / "STOP").touch()

        with (
            patch.object(scout, "collect", side_effect=stop),
            patch.object(scout, "execute") as execute,
        ):
            scout.run(self.run_args(feeds=Path("unused")))
        execute.assert_not_called()

    def test_stop_drains_worker_before_zero_active_terminal_status(self):
        self.add("draining")
        admitted = threading.Event()
        resume_scheduler = threading.Event()
        release_worker = threading.Event()
        worker_finished = threading.Event()
        original_write = scout.write_json

        def record(path, value):
            original_write(path, value)
            if (path.name == "runtime.json" and value.get("active") == 1
                    and value["state"] == "RUNNING" and not admitted.is_set()):
                admitted.set()
                self.assertTrue(resume_scheduler.wait(5))

        def execute(root, job, *unused):
            self.assertTrue(release_worker.wait(5))
            receipt = self.fake_execute(root, job)
            worker_finished.set()
            return receipt

        with patch.object(scout, "write_json", side_effect=record), \
                patch.object(scout, "execute", side_effect=execute), \
                ThreadPoolExecutor(max_workers=1) as controller:
            future = controller.submit(scout.run, self.run_args(concurrency=1, once=False))
            try:
                self.assertTrue(admitted.wait(5))
                (self.root / "STOP").touch()
                resume_scheduler.set()
                with self.assertRaises(TimeoutError):
                    future.result(timeout=0.05)
                self.assertFalse(worker_finished.is_set())
                waiting = json.loads((self.root / "runtime.json").read_text())
                self.assertEqual(waiting["state"], "RUNNING")
                self.assertEqual(waiting["active"], 1)
                release_worker.set()
                returned = future.result(timeout=5)
            finally:
                resume_scheduler.set()
                release_worker.set()
        self.assertTrue(worker_finished.is_set())
        self.assertEqual(returned["runtime"]["state"], "STOPPED")
        self.assertEqual(returned["runtime"]["active"], 0)
        self.assertEqual(returned["jobs"][0]["state"], "NO_LEAD")
        self.assertEqual(returned["runtime"]["attempted_this_run"], 1)

    def test_cooldown_is_interruptible_without_replaying_failed_jobs(self):
        for i in range(5):
            self.add(str(i))

        def fail(root, job, *unused):
            with scout.connect(root) as db:
                db.execute("UPDATE jobs SET state='FAILED' WHERE id=?", (job["id"],))
            return {"state": "FAILED", "finished": time.time()}

        def stop(_):
            (self.root / "STOP").touch()

        with (
            patch.object(scout, "execute", side_effect=fail),
            patch.object(scout.time, "sleep", side_effect=stop),
        ):
            current = scout.run(self.run_args(concurrency=1, once=False))
        self.assertEqual(current["runtime"]["attempted_this_run"], 2)
        self.assertEqual(current["runtime"]["state"], "STOPPED")
        self.assertIsNone(current["runtime"]["cooldown_until"])
        self.assertEqual(sum(j["state"] == "PENDING" for j in current["jobs"]), 3)

    def test_recovery_admits_one_probe_then_restores_configured_capacity(self):
        self.assert_recovery_admission(mixed_outcomes=False)

    def test_old_batch_success_cannot_cancel_required_recovery_probe(self):
        self.assert_recovery_admission(mixed_outcomes=True)

    def test_old_successes_draining_later_cannot_close_open_circuit(self):
        self.assert_recovery_admission(mixed_outcomes=True, separate_batches=True)

    def assert_recovery_admission(self, *, mixed_outcomes, separate_batches=False):
        for i in range(8):
            self.add(str(i))
        clock = [1000.0]
        barrier = threading.Barrier(4)
        probe_started = threading.Event()
        release_probe = threading.Event()
        admission_observed = threading.Event()
        restored = threading.Barrier(3)
        calls, errors = [], []
        lock = threading.Lock()
        real_wait = scout.wait
        first_wait = [True]

        def batch_wait(futures, **options):
            if first_wait[0]:
                first_wait[0] = False
                done, pending = real_wait(futures, timeout=5, return_when=ALL_COMPLETED)
                if separate_batches:
                    first = set(sorted(done, key=lambda f: f.result()["finished"])[:2])
                    return first, (done - first) | pending
                return done, pending
            if probe_started.is_set():
                admission_observed.set()
            return real_wait(futures, **options)

        def execute(root, job, *unused):
            with lock:
                calls.append(job["id"])
                number = len(calls)
            if number <= 4:
                barrier.wait(timeout=5)
                state = "FAILED" if not mixed_outcomes or number <= 2 else "NO_LEAD"
            else:
                if number == 5:
                    probe_started.set()
                    if not release_probe.wait(timeout=5):
                        raise AssertionError("probe was not released")
                else:
                    restored.wait(timeout=5)
                    if number == 8:
                        if not admission_observed.wait(timeout=5):
                            raise AssertionError("admission was not observed")
                        (root / "STOP").touch()
                state = "NO_LEAD"
            with scout.connect(root) as db:
                db.execute("UPDATE jobs SET state=?,finished=? WHERE id=?",
                           (state, clock[0], job["id"]))
            return {"state": state, "finished": clock[0] + number / 1000}

        def advance(_):
            clock[0] += 1

        def run():
            try:
                scout.run(self.run_args(once=False))
            except BaseException as error:
                errors.append(error)

        with (patch.object(scout, "execute", side_effect=execute),
              patch.object(scout, "wait", side_effect=batch_wait),
              patch.object(scout.time, "time", side_effect=lambda: clock[0]),
              patch.object(scout.time, "sleep", side_effect=advance)):
            runner = threading.Thread(target=run)
            runner.start()
            try:
                self.assertTrue(probe_started.wait(timeout=5))
                self.assertTrue(admission_observed.wait(timeout=5))
                self.assertGreaterEqual(clock[0], 1060)
                self.assertEqual(len(calls), 5)
                with scout.connect(self.root) as db:
                    self.assertEqual(db.execute(
                        "SELECT COUNT(*) FROM jobs WHERE state='RUNNING'"
                    ).fetchone()[0], 1)
            finally:
                release_probe.set()
                runner.join(timeout=8)
                if runner.is_alive():
                    (self.root / "STOP").touch()
                    runner.join(timeout=5)
            self.assertFalse(runner.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(len(calls), 8)
        self.assertEqual(len(set(calls)), 8)
        runtime = json.loads((self.root / "runtime.json").read_text())
        self.assertEqual(runtime["concurrency"], 4)
        self.assertEqual(runtime["admission_limit"], 4)
        self.assertFalse(runtime["recovery_probe"])

    def test_restart_preserves_cooldown_then_admits_one_probe(self):
        for i in range(5):
            self.add(str(i))
        circuit_path = self.root / "provider-circuit.json"
        circuit = {"failures": 0, "answer_failures": 0, "cycles": 3, "until": 1100.0}
        scout.write_json(circuit_path, circuit)
        with patch.object(scout.time, "time", return_value=1000.0):
            with patch.object(scout, "execute", side_effect=self.fake_execute) as execute:
                first = scout.run(self.run_args())
        execute.assert_not_called()
        self.assertEqual(first["runtime"]["attempted_this_run"], 0)
        self.assertEqual(first["runtime"]["admission_limit"], 1)
        # Stopping clears the display deadline, not the durable backoff.
        self.assertIsNone(first["runtime"]["cooldown_until"])
        self.assertEqual(json.loads(circuit_path.read_text()), circuit)

        started, release = threading.Event(), threading.Event()
        restored = threading.Barrier(4)
        lock = threading.Lock()
        calls, errors = [], []

        def complete(root, job, *unused):
            with lock:
                calls.append(job["id"])
                number = len(calls)
            if number == 1:
                started.set()
                if not release.wait(timeout=5):
                    raise AssertionError("recovery probe was not released")
            else:
                restored.wait(timeout=5)
            return self.fake_execute(root, job)

        def run():
            try:
                scout.run(self.run_args())
            except BaseException as error:
                errors.append(error)

        with (patch.object(scout.time, "time", return_value=1200.0),
              patch.object(scout, "execute", side_effect=complete)):
            runner = threading.Thread(target=run)
            runner.start()
            try:
                self.assertTrue(started.wait(timeout=5))
                self.assertEqual(len(calls), 1)
                with scout.connect(self.root) as db:
                    self.assertEqual(db.execute(
                        "SELECT COUNT(*) FROM jobs WHERE state='RUNNING'"
                    ).fetchone()[0], 1)
            finally:
                release.set()
                runner.join(timeout=8)
                if runner.is_alive():
                    (self.root / "STOP").touch()
                    runner.join(timeout=5)
            self.assertFalse(runner.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(len(calls), 5)
        self.assertEqual(len(set(calls)), 5)
        self.assertEqual(json.loads(circuit_path.read_text()), {
            "failures": 0, "answer_failures": 0, "cycles": 0, "until": 0.0,
        })

    def test_explicit_new_provider_preserves_the_original_outage(self):
        job_id = self.add("new-provider")
        legacy = self.root / "provider-circuit.json"
        scout.write_json(legacy, dict(failures=0, answer_failures=0, cycles=2, until=2000.0))
        before = legacy.read_bytes()
        with patch.object(scout.time, "time", return_value=1000.0):
            with patch.object(scout, "execute", side_effect=self.fake_execute) as execute:
                old = scout.run(self.run_args())
                execute.assert_not_called()
                new = scout.run(self.run_args(provider_circuit_key="alternative"))
        self.assertEqual(old["runtime"]["attempted_this_run"], 0)
        self.assertEqual(new["runtime"]["attempted_this_run"], 1)
        self.assertEqual(new["jobs"][0]["id"], job_id)
        self.assertEqual(new["jobs"][0]["state"], "NO_LEAD")
        self.assertEqual(legacy.read_bytes(), before)
        self.assertEqual(json.loads((self.root / "provider-circuit-alternative.json").read_text()),
                         dict(failures=0, answer_failures=0, cycles=0, until=0.0))

    def test_error_circuit_validation_and_bounded_deadline(self):
        path = self.root / "provider-circuit.json"
        self.assertEqual(scout.load_error_circuit(path, 1000.0), (0, 0, 0, 0.0))
        valid = {"failures": 1, "answer_failures": 2, "cycles": 5, "until": 2000.0}
        scout.write_json(path, valid)
        self.assertEqual(scout.load_error_circuit(path, 1000.0), (1, 2, 5, 2000.0))
        scout.write_json(path, {**valid, "until": 1e100})
        self.assertEqual(scout.load_error_circuit(path, 1000.0), (1, 2, 5, 4600.0))
        for until in (900.0, 2000.0):
            with self.subTest(stale_success_deadline=until):
                scout.write_json(path, {**valid, "cycles": 0, "until": until})
                self.assertEqual(scout.load_error_circuit(path, 1000.0), (1, 2, 1, until))
        invalid = [
            "[]", "broken", "x" * 4097,
            json.dumps({**valid, "until": float("nan")}),
            json.dumps({**valid, "until": 10 ** 400}),
            json.dumps({**valid, "cycles": True}),
            json.dumps({**valid, "cycles": 6}),
            json.dumps({**valid, "failures": -1}),
            json.dumps({**valid, "unexpected": "ignored?"}),
        ]
        for body in invalid:
            with self.subTest(body=body[:80]):
                path.write_text(body, encoding="utf-8")
                self.assertEqual(scout.load_error_circuit(path, 1000.0), (0, 0, 1, 0.0))

    def test_named_provider_restart_keeps_its_own_backoff(self):
        self.add("named-restart")
        path = self.root / "provider-circuit-alternative.json"
        scout.write_json(path, dict(failures=0, answer_failures=0, cycles=2, until=2000.0))
        before = path.read_bytes()
        with patch.object(scout.time, "time", return_value=1000.0):
            with patch.object(scout, "execute") as execute:
                observed = scout.run(self.run_args(provider_circuit_key="alternative"))
        execute.assert_not_called()
        self.assertEqual(observed["runtime"]["provider_circuit_key"], "alternative")
        self.assertEqual(observed["runtime"]["attempted_this_run"], 0)
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse((self.root / "provider-circuit.json").exists())

    def test_provider_key_rejected_before_queue_or_circuit_mutation(self):
        job_id = self.add("unclaimed")
        for key in ("", "../escape", "a/b", "a\\b", "UPPER", "a.json", "x" * 49,
                    "a\n", "a?b", True, 1, {}):
            with self.subTest(key=key), patch.object(scout, "single_runner") as runner:
                with self.assertRaisesRegex(ValueError, "provider circuit key"):
                    scout.run(self.run_args(provider_circuit_key=key))
                runner.assert_not_called()
        with scout.connect(self.root) as db:
            self.assertEqual(db.execute("SELECT state FROM jobs WHERE id=?", (job_id,)).fetchone()[0], "PENDING")
        self.assertEqual(list(self.root.glob("provider-circuit*")), [])

    def test_persistent_bad_answers_have_separate_circuit_breaker(self):
        for i in range(10):
            self.add(str(i))

        def fail(root, job, *unused):
            with scout.connect(root) as db:
                db.execute("UPDATE jobs SET state='FAILED' WHERE id=?", (job["id"],))
            return {
                "state": "FAILED",
                "failure_scope": "answer",
                "finished": time.time(),
            }

        def stop(_):
            (self.root / "STOP").touch()

        with (
            patch.object(scout, "execute", side_effect=fail),
            patch.object(scout.time, "sleep", side_effect=stop),
        ):
            current = scout.run(self.run_args(concurrency=1, once=False))
        self.assertEqual(current["runtime"]["attempted_this_run"], 8)
        self.assertEqual(sum(j["state"] == "PENDING" for j in current["jobs"]), 2)

    def test_report_feed_splits_distinct_issues(self):
        def response(url, **unused):
            if "/search/issues?" in url:
                return json.dumps(
                    {
                        "items": [
                            {
                                "html_url": f"https://github.com/a/b/issues/{i}",
                                "title": str(i),
                                "body": "public bug report",
                            }
                            for i in range(2)
                        ]
                    }
                )
            if "/commits/" in url:
                return json.dumps({"sha": "a" * 40})
            if "/issues?" in url:
                return "[]"
            return json.dumps({
                "private": False, "has_pull_requests": True,
                "pull_request_creation_policy": "collaborators_only",
            })

        with (
            patch.object(scout, "fetch", side_effect=response),
            patch.object(scout, "reviewed_lessons", return_value=[]),
        ):
            packets = scout.collect_source(
                {
                    "repo": "a/b",
                    "name": "test",
                    "question": "triage",
                    "issue_limit": 8,
                    "split_reports": True,
                }
            )
        self.assertEqual(len(packets), 2)
        self.assertNotEqual(packets[0]["name"], packets[1]["name"])
        self.assertTrue(all(len(p["sources"]) == 1 for p in packets))
        self.assertTrue(all(
            p["repository_settings"]["pull_request_creation_policy"] == "collaborators_only"
            for p in packets
        ))

    def test_private_or_oversized_packet_rejected(self):
        for url in (
            "http://github.com/a",
            "https://127.0.0.1/a",
            "https://github.com.evil.test/a",
            "file:///secret",
        ):
            bad = packet()
            bad["sources"][0]["url"] = url
            with self.assertRaises(ValueError):
                scout.enqueue(self.root, bad)
        bad = packet()
        bad["sources"][0]["text"] = "x" * 25000
        with self.assertRaises(ValueError):
            scout.enqueue(self.root, bad)

    def test_exact_evidence_required_no_invented_ready(self):
        self.assertEqual(scout.validate_result(result(), packet())["decision"], "lead")
        for change in (
            {"decision": "READY"},
            {"evidence": []},
            {"evidence": [{"url": "https://github.com/fake", "quote": "x"}]},
        ):
            with self.assertRaises(ValueError):
                scout.validate_result(dict(result(), **change), packet())
        bad = result()
        bad["evidence"][0]["quote"] = "imaginary measured speedup"
        with self.assertRaises(ValueError):
            scout.validate_result(bad, packet())

    def test_json_fence_only_no_arbitrary_prose(self):
        value = json.dumps(result())
        self.assertEqual(scout.parse_answer(value), result())
        self.assertEqual(scout.parse_answer("```json\n" + value + "\n```"), result())
        with self.assertRaises(ValueError):
            scout.parse_answer("I ran everything! " + value)

    def test_multiline_quote_can_omit_number_prefix_only(self):
        value = result()
        value["evidence"][0]["quote"] = "return values[index] + 1"
        source = packet()
        source["sources"][0]["text"] = "12: return values[index]\n13:     + 1"
        self.assertEqual(scout.validate_result(value, source), value)
        value["evidence"][0]["quote"] = "return values[index] + 2"
        with self.assertRaises(ValueError):
            scout.validate_result(value, source)

    def test_quote_cannot_change_numeric_code_into_a_line_prefix(self):
        source = packet()
        source["sources"][0]["text"] = "1: return {\n2:     42: value,\n3: }"
        for quote in ("42: value,", "2:     42: value,"):
            value = result()
            value["evidence"][0]["quote"] = quote
            self.assertEqual(scout.validate_result(value, source), value)
        for quote in ("99: value,", "2:     99: value,"):
            value["evidence"][0]["quote"] = quote
            with self.subTest(quote=quote), self.assertRaisesRegex(ValueError, "not a supplied excerpt"):
                scout.validate_result(value, source)

    def test_issue_numbers_are_not_controller_line_annotations(self):
        source = packet()
        url = "https://github.com/a/b/issues/42"
        source["sources"][0].update(url=url, text="42: value,")
        value = result()
        value["evidence"] = [{"url": url, "quote": "42: value,"}]
        self.assertEqual(scout.validate_result(value, source), value)
        value["evidence"][0]["quote"] = "99: value,"
        with self.assertRaisesRegex(ValueError, "not a supplied excerpt"):
            scout.validate_result(value, source)

    def test_comment_quote_cannot_be_attributed_to_parent_or_sibling(self):
        source = packet()
        parent = "https://github.com/a/b/issues/42"
        comment = parent + "#issuecomment-51"
        source["sources"] = [
            {"url": parent, "text": "Initial failure report"},
            {"url": comment, "text": "The configuration workaround held here."},
            {"url": parent + "#issuecomment-52", "text": "A different observation"},
        ]
        value = result()
        for url in (parent, parent + "#issuecomment-52", comment):
            value["evidence"] = [{
                "url": url, "quote": "The configuration workaround held here.",
            }]
            with self.subTest(url=url):
                if url == comment:
                    self.assertEqual(scout.validate_result(value, source), value)
                else:
                    with self.assertRaisesRegex(ValueError, "not a supplied excerpt"):
                        scout.validate_result(value, source)

    def test_quote_can_omit_some_line_annotations_without_deleting_code(self):
        source = packet()
        source["sources"][0]["text"] = "12: first()\n13: second()\n14: last()"
        value = result()
        for quote in ("first() 13: second() last()", "12: first() second() 14: last()"):
            value["evidence"][0]["quote"] = quote
            self.assertEqual(scout.validate_result(value, source), value)
        value["evidence"][0]["quote"] = "first() 99: second() last()"
        with self.assertRaisesRegex(ValueError, "not a supplied excerpt"):
            scout.validate_result(value, source)

    def test_optional_line_annotation_on_blank_lines_preserves_contiguity(self):
        source = packet()
        source["sources"][0]["text"] = "12: first()\n13: \n14: last()"
        value = result()
        value["evidence"][0]["quote"] = "first() 14: last()"
        self.assertEqual(scout.validate_result(value, source), value)
        source["sources"][0]["text"] = "12: first()\n13: important()\n14: last()"
        with self.assertRaisesRegex(ValueError, "not a supplied excerpt"):
            scout.validate_result(value, source)

    def test_optional_annotations_match_explicit_small_variant_reference(self):
        for lines in (("first()", "second()", "last()"),
                      ("return {", "    42: value,", "}"),
                      ("first()", "", "last()")):
            numbered = [f"{12 + i}: {line}" for i, line in enumerate(lines)]
            variants = {
                " ".join("\n".join(parts).split())
                for parts in itertools.product(*[(a, b) for a, b in zip(numbered, lines)])
            }
            probes = {"99: value,", "first() 99: second() last()", "first() last()", ""}
            for variant in variants:
                words = variant.split()
                probes.update(" ".join(words[start:end]) for start in range(len(words))
                              for end in range(start + 1, len(words) + 1))
            for quote in probes:
                expected = bool(quote) and any(quote in v for v in variants)
                with self.subTest(lines=lines, quote=quote):
                    self.assertEqual(scout.supplied_excerpt_contains(
                        quote, "\n".join(numbered), numbered=True), expected)

    def test_multiple_windows_of_one_url_remain_individually_quotable(self):
        source = packet()
        url = source["sources"][0]["url"]
        source["sources"].append(
            {"url": url, "text": "80: assert index >= 0", "truncated": True}
        )
        for quote in ("return values[index]", "assert index >= 0"):
            value = result()
            value["evidence"] = [{"url": url, "quote": quote}]
            self.assertEqual(scout.validate_result(value, source), value)
        value["evidence"][0]["quote"] = "return values[index] assert index >= 0"
        with self.assertRaises(ValueError):
            scout.validate_result(value, source)

    def test_valid_json_does_not_license_quote_character_changes(self):
        for original, miscopied in (
            ('warn("deprecated") ends with \\', 'warn("deprecated") ends with "'),
            ('中文 «quoted»\nsecond line', '中文 "quoted"\nsecond line'),
            (r'pattern = r"\s*token"', r'pattern = r"\\s*token"'),
        ):
            source = packet()
            source["sources"][0]["text"] = original
            for quote, accepted in ((original, True), (miscopied, False)):
                value = result()
                value["evidence"][0]["quote"] = quote
                decoded = scout.parse_answer(json.dumps(value))
                with self.subTest(quote=quote):
                    if accepted:
                        self.assertEqual(scout.validate_result(decoded, source), value)
                    else:
                        with self.assertRaisesRegex(ValueError, "not a supplied excerpt"):
                            scout.validate_result(decoded, source)

    def test_automatic_feed_rejects_private_repository(self):
        with patch.object(scout, "fetch", return_value='{"private": true}'):
            with self.assertRaisesRegex(ValueError, "private"):
                scout.collect_source({"repo": "owner/private"}, True)

    def test_invalid_answer_preserved_as_untrusted(self):
        self.add()
        job = scout.claim(self.root, 12, 200000, 2048)
        response = {
            "ok": True,
            "text": "{}",
            "tools_advertised": 0,
            "tool_calls_executed": 0,
            "finish_reason": "stop",
            "usage": {"total_tokens": 321},
        }
        with patch.object(
            scout.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 0, json.dumps(response), ""),
        ):
            receipt = scout.execute(self.root, job, sys.executable, 30, 2048)
        self.assertEqual(receipt["error"], "unexpected result fields")
        self.assertEqual(receipt["charged_tokens_or_reservation"], 321)
        raw = json.loads(
            (self.root / "results" / (job["id"] + ".answer.json")).read_text()
        )
        self.assertTrue(raw["untrusted"])
        self.assertEqual(raw["text"], "{}")

    def test_failed_answers_preserve_reported_usage_in_database_without_analysis(self):
        from kimi_scout_funnel import inspect as inspect_funnel

        for index, text in enumerate(("{'decision': 'lead'}", "{}")):
            with self.subTest(text=text):
                self.add(str(index))
                job = scout.claim(self.root, 12, 200000, 2048)
                response = {
                    "ok": True, "text": text, "tools_advertised": 0,
                    "tool_calls_executed": 0, "finish_reason": "stop",
                    "usage": {"total_tokens": 321, "input_tokens": 300,
                              "output_tokens": 21, "headers": "PRIVATE"},
                }
                with patch.object(
                    scout.subprocess, "run", return_value=subprocess.CompletedProcess(
                        [], 0, json.dumps(response), ""
                    )
                ) as backend:
                    receipt = scout.execute(self.root, job, sys.executable, 30, 2048)
                self.assertEqual(backend.call_count, 1)
                self.assertEqual(receipt["state"], "FAILED")
                self.assertEqual(receipt["failure_scope"], "answer")
                with scout.connect(self.root) as db:
                    row = db.execute("SELECT state,result FROM jobs WHERE id=?", (job["id"],)).fetchone()
                stored = json.loads(row["result"])
                self.assertEqual(row["state"], "FAILED")
                self.assertIsInstance(stored, dict)
                self.assertEqual(stored["usage"]["total_tokens"], 321)
                self.assertNotIn("analysis", stored)
                self.assertFalse(stored["qualified"])
                self.assertNotIn("PRIVATE", json.dumps(stored))
                # All-history SQL readers must not depend on the dashboard's
                # 500-row answer-artifact fallback to count this failed call.
                (self.root / "results" / f"{job['id']}.answer.json").unlink()
                report = inspect_funnel(self.root)
                self.assertEqual(report["research"]["reported_tokens"], 321 * (index + 1))
                self.assertEqual(report["research"]["jobs_with_reported_usage"], index + 1)

    def test_quote_invalid_hint_stays_failed_and_charged(self):
        source = packet()
        source["sources"][0]["text"] = r'pattern = r"\s*token"'
        scout.enqueue(self.root, source)
        job = scout.claim(self.root, 12, 200000, 2048)
        value = result()
        value["evidence"][0]["quote"] = r'pattern = r"\\s*token"'
        text = json.dumps(value)
        response = dict(ok=True, text=text, tools_advertised=0,
                        tool_calls_executed=0, finish_reason="stop",
                        usage={"total_tokens": 321})
        with patch.object(scout.subprocess, "run", return_value=
                          subprocess.CompletedProcess([], 0, json.dumps(response), "")):
            receipt = scout.execute(self.root, job, sys.executable, 30, 2048)
        self.assertEqual(receipt["state"], "FAILED")
        self.assertEqual(receipt["failure_scope"], "answer")
        self.assertEqual(receipt["charged_tokens_or_reservation"], 321)
        self.assertIn("not a supplied excerpt", receipt["error"])
        raw = json.loads((self.root / "results" / (job["id"] + ".answer.json")).read_text())
        self.assertTrue(raw["untrusted"])
        self.assertEqual(raw["text"], text)
        with scout.connect(self.root) as db:
            state = db.execute("SELECT state FROM jobs WHERE id=?", (job["id"],)).fetchone()[0]
        self.assertEqual(state, "FAILED")

    def test_failed_call_preserves_usage_observation_separately_from_reservation(self):
        self.add()
        job = scout.claim(self.root, 12, 200000, 2048)
        response = {
            "ok": False, "error": "backend_failure", "error_type": "RuntimeError",
            "observed_usage": {"total_tokens": 110, "input_tokens": 100,
                               "output_tokens": 10, "headers": "PRIVATE"},
        }
        with patch.object(
            scout.subprocess, "run",
            return_value=subprocess.CompletedProcess([], 1, json.dumps(response), ""),
        ):
            receipt = scout.execute(self.root, job, sys.executable, 30, 2048)
        self.assertEqual(receipt["state"], "FAILED")
        self.assertEqual(receipt["charge_basis"], "reservation")
        self.assertEqual(receipt["charged_tokens_or_reservation"], job["charge"])
        self.assertIsNone(receipt["token_accounting"]["reported_usage"])
        observed = receipt["token_accounting"]["interrupted_usage_observation"]
        self.assertEqual(observed["total_tokens"], 110)
        self.assertNotIn("PRIVATE", json.dumps(receipt))
        saved = json.loads((self.root / "results" / f"{job['id']}.json").read_text())
        self.assertEqual(saved["token_accounting"], receipt["token_accounting"])
        with scout.connect(self.root) as db:
            stored = json.loads(db.execute("SELECT result FROM jobs WHERE id=?", (job["id"],)).fetchone()[0])
        self.assertIsNone(stored["usage"])
        self.assertEqual(stored["token_accounting"], receipt["token_accounting"])

    def test_failed_answer_with_reported_zero_is_not_a_token_reservation(self):
        self.add()
        job = scout.claim(self.root, 12, 200000, 2048)
        response = {"ok": False, "error": "incomplete_response",
                    "usage": {"total_tokens": 0}}
        with patch.object(
            scout.subprocess, "run",
            return_value=subprocess.CompletedProcess([], 1, json.dumps(response), ""),
        ):
            receipt = scout.execute(self.root, job, sys.executable, 30, 2048)
        self.assertEqual(receipt["charged_tokens_or_reservation"], 0)
        self.assertEqual(receipt["charge_basis"], "provider_report")
        self.assertEqual(receipt["token_accounting"]["reported_usage"]["total_tokens"], 0)
        self.assertIsNone(receipt["token_accounting"]["interrupted_usage_observation"])
        with scout.connect(self.root) as db:
            stored = json.loads(db.execute("SELECT result FROM jobs WHERE id=?", (job["id"],)).fetchone()[0])
        self.assertEqual(stored["usage"]["total_tokens"], 0)

    def test_output_budget_exhaustion_is_failed_answer_not_provider_outage(self):
        response = dict(ok=False, error="incomplete_response", finish_reason="length",
                        tools_advertised=0, tool_calls_executed=0, text="partial JSON",
                        usage=dict(total_tokens=16384))
        for index, change in enumerate(({}, {"finish_reason": None},
                                        {"finish_reason": "content_filter"},
                                        {"http_status": 429}, {"tools_advertised": 1},
                                        {"tool_calls_executed": 1}, {"error": "backend_failure"})):
            with self.subTest(change=change):
                self.add(str(index))
                job = scout.claim(self.root, 0, 0, 2048)
                with patch.object(scout.subprocess, "run", return_value=subprocess.CompletedProcess(
                        [], 1, json.dumps({**response, **change}), "")):
                    receipt = scout.execute(self.root, job, sys.executable, 30, 2048)
                self.assertEqual(receipt["state"], "FAILED")
                self.assertIsNone(receipt["result"])
                self.assertEqual(receipt["failure_scope"],
                                 "provider_or_infrastructure" if change else "answer")
                self.assertEqual(receipt["charged_tokens_or_reservation"], 16384)

    def test_success_is_only_review_and_records_usage(self):
        self.add()
        job = scout.claim(self.root, 12, 200000, 2048)
        response = {
            "ok": True,
            "text": json.dumps(result()),
            "usage": {"total_tokens": 321},
            "model_alias": "test",
            "tools_advertised": 0,
            "tool_calls_executed": 0,
        }
        with patch.object(
            scout.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 0, json.dumps(response), ""),
        ) as run:
            receipt = scout.execute(self.root, job, sys.executable, 30, 2048)
        self.assertEqual(receipt["state"], "REVIEW")
        self.assertFalse(receipt["result"]["qualified"])
        self.assertEqual(receipt["charged_tokens_or_reservation"], 321)
        self.assertIn("-I", run.call_args.args[0])
        self.assertNotIn("shell", run.call_args.kwargs)
        request = json.loads(run.call_args.kwargs["input"])
        self.assertEqual(request["max_output_tokens"], 2048)
        self.assertIn(scout.SYSTEM, request["prompt"])
        recorded = json.loads(
            (self.root / "results" / f"{job['id']}.request.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(recorded, request)
        arguments = run.call_args.args[0]
        live = Path(arguments[arguments.index("--progress-file") + 1])
        self.assertTrue(live.is_absolute())
        self.assertEqual(live, self.root / "results" / f"{job['id']}.live.json")
        self.assertNotIn("api_key", json.dumps(recorded))

    def test_execute_resolves_relative_root_before_changing_subprocess_cwd(self):
        self.add()
        job = scout.claim(self.root, 12, 200000, 2048)
        response = {
            "ok": True,
            "text": json.dumps(result()),
            "tools_advertised": 0,
            "tool_calls_executed": 0,
        }
        previous = Path.cwd()
        try:
            os.chdir(self.root.parent)
            with patch.object(
                scout.subprocess,
                "run",
                return_value=subprocess.CompletedProcess(
                    [], 0, json.dumps(response), ""
                ),
            ) as run:
                receipt = scout.execute(
                    Path(self.root.name), job, sys.executable, 30, 2048
                )
        finally:
            os.chdir(previous)
        self.assertEqual(receipt["state"], "REVIEW")
        self.assertTrue(run.call_args.kwargs["cwd"].is_absolute())
        arguments = run.call_args.args[0]
        self.assertEqual(
            Path(arguments[arguments.index("--progress-file") + 1]),
            self.root / "results" / f"{job['id']}.live.json",
        )

    def test_failure_and_timeout_not_retried_or_secret_logged(self):
        for name, response in (
            ("exit", subprocess.CompletedProcess([], 1, "secret", "api_key=SECRET")),
            ("timeout", subprocess.TimeoutExpired("secret", 30)),
        ):
            self.add(name)
            job = scout.claim(self.root, 12, 200000, 2048)
            kwargs = (
                {"side_effect": response}
                if isinstance(response, Exception)
                else {"return_value": response}
            )
            with patch.object(scout.subprocess, "run", **kwargs):
                receipt = scout.execute(self.root, job, sys.executable, 30, 2048)
            self.assertEqual(receipt["state"], "FAILED")
            self.assertEqual(receipt["charged_tokens_or_reservation"], job["charge"])
            self.assertNotIn("secret", json.dumps(receipt).lower())
            recorded = (self.root / "results" / f"{job['id']}.request.json").read_text(
                encoding="utf-8"
            )
            self.assertNotIn("secret", recorded.lower())
            live = (self.root / "results" / f"{job['id']}.live.json").read_text(
                encoding="utf-8"
            )
            self.assertEqual(json.loads(live)["phase"], "failed")
            self.assertNotIn("secret", live.lower())
        self.assertIsNone(scout.claim(self.root, 12, 200000, 2048))

    def test_timeout_preserves_only_visible_partial_progress(self):
        self.add()
        job = scout.claim(self.root, 12, 200000, 2048)
        path = self.root / "results" / f"{job['id']}.live.json"

        def timeout(*unused, **kwargs):
            scout.write_json(
                path,
                {
                    "text": "partial answer",
                    "phase": "streaming",
                    "updated_at": time.time(),
                },
            )
            raise subprocess.TimeoutExpired("private command", 30, stderr="SECRET")

        with patch.object(scout.subprocess, "run", side_effect=timeout):
            receipt = scout.execute(self.root, job, sys.executable, 30, 2048)
        self.assertEqual(receipt["state"], "FAILED")
        live = json.loads(path.read_text())
        self.assertEqual(live["text"], "partial answer")
        self.assertEqual(live["phase"], "failed")
        self.assertEqual(live["last_active_phase"], "streaming")
        self.assertEqual(receipt["failure_phase"], "streaming")
        self.assertNotIn("SECRET", path.read_text())

    def test_backend_failure_phase_is_whitelisted(self):
        for index, phase in enumerate(("requesting", "streaming", "SECRET", None, {})):
            with self.subTest(phase=phase):
                self.add(f"phase-case-{index}")
                job = scout.claim(self.root, 12, 200000, 2048)
                response = {"ok": False, "error": "request_timeout",
                            "error_type": "TimeoutError", "failure_phase": phase}
                with patch.object(scout.subprocess, "run", return_value=
                                  subprocess.CompletedProcess([], 1, json.dumps(response), "PRIVATE")):
                    receipt = scout.execute(self.root, job, sys.executable, 30, 2048)
                if phase in ("requesting", "streaming"):
                    self.assertEqual(receipt["failure_phase"], phase)
                else:
                    self.assertNotIn("failure_phase", receipt)
                self.assertNotIn("SECRET", json.dumps(receipt))
                self.assertNotIn("PRIVATE", json.dumps(receipt))

    def test_hard_timeout_preserves_requesting_but_not_unknown_phase(self):
        for phase in ("requesting", "SECRET"):
            with self.subTest(phase=phase):
                self.add(phase)
                job = scout.claim(self.root, 12, 200000, 2048)
                path = self.root / "results" / f"{job['id']}.live.json"

                def timeout(*unused, **kwargs):
                    scout.write_json(path, {"phase": phase, "text": "", "headers": "SECRET"})
                    raise subprocess.TimeoutExpired("PRIVATE", 30)

                with patch.object(scout.subprocess, "run", side_effect=timeout):
                    receipt = scout.execute(self.root, job, sys.executable, 30, 2048)
                live = json.loads(path.read_text())
                if phase == "requesting":
                    self.assertEqual(live["last_active_phase"], phase)
                    self.assertEqual(receipt["failure_phase"], phase)
                else:
                    self.assertNotIn("last_active_phase", live)
                    self.assertNotIn("failure_phase", receipt)
                self.assertNotIn("SECRET", json.dumps(live))

    def test_backend_http_status_is_observed_not_inferred(self):
        for index, status in enumerate((400, 401, 403, 429, 500, 502, 599,
                                        100, 200, 399, 600, True, 429.0,
                                        "429", "SECRET", None, {})):
            with self.subTest(status=status):
                self.add(f"http-status-{index}")
                job = scout.claim(self.root, 100, 2000000, 2048)
                response = {"ok": False, "error": "backend_failure",
                            "error_type": "InternalServerError", "http_status": status,
                            "headers": "SECRET", "body": "SECRET"}
                with patch.object(scout.subprocess, "run", return_value=
                                  subprocess.CompletedProcess([], 75, json.dumps(response), "SECRET")):
                    receipt = scout.execute(self.root, job, sys.executable, 30, 2048)
                if type(status) is int and 400 <= status <= 599:
                    self.assertEqual(receipt["provider_http_status"], status)
                else:
                    self.assertNotIn("provider_http_status", receipt)
                self.assertNotIn("SECRET", json.dumps(receipt))
                self.assertEqual(receipt["charge_basis"], "reservation")

    def test_http_status_on_success_or_answer_failure_is_ignored(self):
        for index, valid in enumerate((True, False)):
            self.add(f"http-success-{index}")
            job = scout.claim(self.root, 12, 200000, 2048)
            response = {"ok": True, "text": json.dumps(result()) if valid else "invalid",
                        "tools_advertised": 0, "tool_calls_executed": 0, "http_status": 500}
            with patch.object(scout.subprocess, "run", return_value=
                              subprocess.CompletedProcess([], 0, json.dumps(response), "")):
                receipt = scout.execute(self.root, job, sys.executable, 30, 2048)
            self.assertNotIn("provider_http_status", receipt)

    def test_unexpected_tool_capability_is_rejected(self):
        self.add()
        job = scout.claim(self.root, 12, 200000, 2048)
        response = {
            "ok": True,
            "text": json.dumps(result()),
            "tools_advertised": 1,
            "tool_calls_executed": 0,
        }
        with patch.object(
            scout.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 0, json.dumps(response), ""),
        ):
            self.assertEqual(
                scout.execute(self.root, job, sys.executable, 30, 2048)["state"],
                "FAILED",
            )

    def test_safe_fixed_remote_fetch(self):
        for url in (
            "https://localhost/",
            "https://api.github.com@evil.test/",
            "https://api.github.com:443/x",
            "file:///secret",
        ):
            with self.assertRaises(ValueError):
                scout.fetch(url)
        with self.assertRaises(ValueError):
            scout.NoRedirect().redirect_request(None, None, None, None, None, None)

    def test_github_auth_prefers_process_token_without_credential_helper(self):
        with patch.dict(os.environ, {"GH_TOKEN": "test-token", "GITHUB_TOKEN": "other"}):
            with patch.object(scout.subprocess, "run") as credential_helper:
                self.assertEqual(scout.github_auth_header(), "Bearer test-token")
                credential_helper.assert_not_called()
        with patch.dict(os.environ, {"GH_TOKEN": "bad\nheader"}):
            with self.assertRaises(ValueError):
                scout.github_auth_header()

    def test_single_runner_lock(self):
        with scout.single_runner(self.root):
            with self.assertRaises(OSError):
                with scout.single_runner(self.root):
                    self.fail("duplicate runner admitted")

    def test_stop_cli_does_not_touch_other_processes(self):
        self.assertEqual(scout.main(["--root", str(self.root), "stop"]), 0)
        self.assertTrue((self.root / "STOP").exists())
        self.assertTrue(scout.status(self.root)["stop_requested"])


if __name__ == "__main__":
    unittest.main()
