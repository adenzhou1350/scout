"""Local-only viewer checks: no model, external network or GPU calls."""

import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))


def load(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


dashboard = load("kimi_scout_dashboard")
scout = load("kimi_scout")


class DashboardTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        scout.initialize(self.root)
        self.packet = {
            "name": "public issue review",
            "repo": "a/b",
            "question": "Review a public snippet",
            "sources": [{"url": "https://github.com/a/b/issues/1", "text": "return x"}],
        }
        self.job_id = scout.enqueue(self.root, self.packet)
        self.inbox = dashboard.Inbox(self.root)

    def artifact(self, suffix, value):
        scout.write_json(self.root / "results" / f"{self.job_id}.{suffix}.json", value)

    @staticmethod
    def payload(snapshot):
        return {key: value for key, value in snapshot.items() if key not in ("snapshot", "live_status")}

    def test_current_runtime_does_not_wait_for_or_relabel_old_history(self):
        now = time.time()
        scout.write_json(self.root / "runtime.json", {"pid": 11, "state": "STOPPED", "active": 0})
        with patch.object(dashboard, "process_alive", return_value=False):
            initial = self.inbox.cached_state()
        self.inbox._snapshot_at = time.monotonic() - 60
        self.inbox._snapshot_success_at = time.monotonic() - 60
        scout.write_json(self.root / "runtime.json", {
            "pid": 22, "state": "RUNNING", "active": 2, "concurrency": 4, "heartbeat_at": now,
        })
        started, release = threading.Event(), threading.Event()
        def slow_history():
            started.set()
            if not release.wait(3):
                raise TimeoutError("release the historical refresh")
            return initial
        with patch.object(self.inbox, "state", side_effect=slow_history), patch.object(dashboard, "process_alive", return_value=True):
            try:
                before = time.monotonic()
                value = self.inbox.cached_state()
                self.assertLess(time.monotonic() - before, 0.5)
                self.assertTrue(started.wait(1))
                self.assertTrue(value["snapshot"]["stale"])
                self.assertEqual(value["runtime"]["pid"], 11)  # historical provenance unchanged
                self.assertEqual(value["live_status"]["runtime"]["pid"], 22)
                self.assertEqual(value["live_status"]["runtime"]["active"], 2)
                self.assertTrue(value["live_status"]["runtime"]["alive"])
                self.assertFalse(value["live_status"]["stale"])
                self.assertEqual(self.inbox._snapshot["runtime"]["pid"], 11)
                (self.root / "runtime.json").unlink()
                self.assertIsNone(self.inbox.cached_state()["live_status"]["runtime"])
            finally:
                release.set()

    def test_live_status_has_no_historical_sql_or_queue_side_effects(self):
        before = (self.root / "scout.sqlite").read_bytes()
        with patch.object(self.inbox, "rows", side_effect=AssertionError("historical scan")), patch.object(
            self.inbox, "activity_rows", side_effect=AssertionError("historical scan")
        ):
            value = self.inbox.live_status()
        self.assertIsNone(value["runtime"])
        self.assertEqual(before, (self.root / "scout.sqlite").read_bytes())

    def test_current_non_numeric_heartbeat_does_not_crash_status_read(self):
        for heartbeat in (None, "not a timestamp", [], {}, True):
            with self.subTest(heartbeat=heartbeat):
                scout.write_json(self.root / "runtime.json", {
                    "pid": 12, "state": "RUNNING", "heartbeat_at": heartbeat,
                })
                with patch.object(dashboard, "process_alive", return_value=True):
                    value = self.inbox.live_status()
                self.assertTrue(value["runtime"]["alive"])
                self.assertTrue(value["warnings"])

    def test_read_only_database(self):
        before = (self.root / "scout.sqlite").read_bytes()
        self.assertEqual(self.inbox.state()["summary"]["total_jobs"], 1)
        self.assertEqual(self.inbox.detail(self.job_id)["packet"], self.packet)
        self.assertEqual(before, (self.root / "scout.sqlite").read_bytes())
        with closing(sqlite3.connect(self.root / "scout.sqlite")) as db:
            self.assertEqual(
                db.execute("SELECT state FROM jobs").fetchone()[0], "PENDING"
            )

    def test_http_snapshot_cache_single_flights_history_projection(self):
        with patch.object(self.inbox, "state", wraps=self.inbox.state) as state:
            first = self.inbox.cached_state()
            second = self.inbox.cached_state()
        self.assertEqual(self.payload(first), self.payload(second))
        self.assertFalse(first["snapshot"]["stale"])
        self.assertFalse(second["snapshot"]["stale"])
        self.assertIsNot(first, self.inbox._snapshot)
        self.assertEqual(first["jobs"], self.inbox._snapshot["jobs"])
        self.assertEqual(state.call_count, 1)

    def test_expired_snapshot_serves_stale_while_one_refresh_runs(self):
        first = self.inbox.cached_state()
        self.inbox._snapshot_at = time.monotonic() - 31
        started, release = threading.Event(), threading.Event()

        def slow_state():
            started.set()
            if not release.wait(3):
                raise TimeoutError("test refresh release did not arrive")
            return {"generation": 2}

        with patch.object(self.inbox, "state", side_effect=slow_state) as state:
            try:
                before = time.monotonic()
                response = self.inbox.cached_state()
                self.assertEqual(self.payload(response), self.payload(first))
                self.assertTrue(response["snapshot"]["refreshing"])
                self.assertLess(time.monotonic() - before, 0.5)
                self.assertTrue(started.wait(1))
                self.assertEqual(self.payload(self.inbox.cached_state()), self.payload(first))
                self.assertEqual(state.call_count, 1)
            finally:
                release.set()
            deadline = time.monotonic() + 2
            while self.inbox._snapshot_refreshing and time.monotonic() < deadline:
                time.sleep(0.01)
        self.assertEqual(self.payload(self.inbox.cached_state()), {
            "generation": 2, "stop_control": {"present": False, "reason": None}})

    def test_failed_refresh_keeps_last_good_snapshot(self):
        first = self.inbox.cached_state()
        self.inbox._snapshot_at = time.monotonic() - 31
        with patch.object(self.inbox, "state", side_effect=OSError):
            self.assertEqual(self.payload(self.inbox.cached_state()), self.payload(first))
            deadline = time.monotonic() + 2
            while self.inbox._snapshot_refreshing and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertFalse(self.inbox._snapshot_refreshing)
            response = self.inbox.cached_state()
            self.assertEqual(self.payload(response), self.payload(first))
            self.assertTrue(response["snapshot"]["stale"])
            self.assertTrue(response["snapshot"]["refresh_failed"])

    def test_failed_refresh_does_not_reset_snapshot_evidence_age(self):
        scout.write_json(self.root / "runtime.json", {
            "pid": 123, "state": "RUNNING", "heartbeat_at": 999, "active": 1,
        })
        with (
            patch.object(dashboard.time, "monotonic", return_value=100),
            patch.object(dashboard.time, "time", return_value=1000),
            patch.object(dashboard, "process_alive", return_value=True),
        ):
            first = self.inbox.cached_state()
        with (
            patch.object(self.inbox, "state", side_effect=OSError),
            patch.object(dashboard.time, "monotonic", return_value=200),
        ):
            self.inbox._refresh_snapshot()
        with (
            patch.object(dashboard.time, "monotonic", return_value=201),
            patch.object(dashboard.time, "time", return_value=1101),
            patch.object(self.inbox, "state") as retry,
        ):
            old = self.inbox.cached_state()
        self.assertEqual(self.payload(old), self.payload(first))
        self.assertEqual(old["now"], 1000)
        self.assertIn("snapshot", old)
        self.assertEqual(old["snapshot"], {
            "served_at": 1101, "age_seconds": 101.0, "stale": True,
            "refreshing": False, "refresh_failed": True,
        })
        retry.assert_not_called()  # Failed refresh still throttles retry storms.
        with (
            patch.object(self.inbox, "state", return_value={"now": 1131, "runtime": {"alive": False}}),
            patch.object(dashboard.time, "monotonic", return_value=231),
        ):
            self.inbox._refresh_snapshot()
        with patch.object(dashboard.time, "monotonic", return_value=232):
            fresh = self.inbox.cached_state()
        self.assertEqual(fresh["now"], 1131)
        self.assertFalse(fresh["snapshot"]["stale"])
        self.assertFalse(fresh["snapshot"]["refresh_failed"])
        self.assertEqual(fresh["snapshot"]["age_seconds"], 1.0)

    def test_slow_successful_refresh_keeps_observation_start_age(self):
        clock = [100]

        def slow_state():
            clock[0] += 40
            return {"now": 1000, "runtime": {"alive": True}}

        with (
            patch.object(dashboard.time, "monotonic", side_effect=lambda: clock[0]),
            patch.object(self.inbox, "state", side_effect=slow_state),
        ):
            first = self.inbox.cached_state()
            clock[0] = 200
            self.inbox._refresh_snapshot()
            response = self.inbox.cached_state()
        for value in (first, response):
            self.assertIn("snapshot", value)
            self.assertTrue(value["snapshot"]["stale"])
            self.assertFalse(value["snapshot"]["refresh_failed"])
            self.assertEqual(value["snapshot"]["age_seconds"], 40.0)

    @unittest.skipUnless(shutil.which("node"), "Node needed for offline DOM checks")
    def test_stale_snapshot_does_not_render_live_workers_or_delivery(self):
        page = (SCRIPTS / "kimi_scout_dashboard.html").read_text(encoding="utf-8")
        script = page.split("<script>", 1)[1].split("</script>", 1)[0]
        renderer = script.split("  function renderHistory() {", 1)[0]
        harness = """
const elements = new Map();
function element() {
  return {children:[], firstElementChild:{},
    append(...v) {this.children.push(...v);},
    replaceChildren(...v) {this.children=v;}, addEventListener() {},
    set innerHTML(v) {throw Error('Unsafe HTML rendering');}};
}
global.document={createElement:element,getElementById(id) {
  if(!elements.has(id)) elements.set(id,element()); return elements.get(id);
}};
"""
        exercise = """
  function renderHistory() {}
  state={now:1000, runtime:{alive:true,state:'RUNNING',heartbeat_at:999,active:1,concurrency:2},
    summary:{counts:{RUNNING:1}},jobs:[{id:'a',name:'saved running task',state:'RUNNING'}],
    delivery:{alive:true,heartbeat_fresh:true,heartbeat_at:999,state:'RUNNING',active:2,concurrency:3}};
  const result=[];
  for(const snapshot of [
    {served_at:1000,age_seconds:0,stale:false},
    {served_at:1600,age_seconds:600,stale:true,refresh_failed:true},
    {served_at:1001,age_seconds:0,stale:false},
  ]) {
    state.snapshot=snapshot; renderOverview();
    result.push({total:$('totalCapacity').textContent,flow:$('flowStatus').textContent,
      label:$('runtimeLabel').textContent,delivery:$('deliveryCapacity').textContent,
      worker:$('workers').children[0].children[1].textContent,
      warning:$('warnings').textContent,refresh:$('refreshTime').textContent});
  }
  state.snapshot={served_at:1600,age_seconds:600,stale:true};
  for(const current of [
    {observed_at:1600,stale:false,
      runtime:{pid:22,alive:true,state:'RUNNING',heartbeat_at:1599,active:0,concurrency:2,budget_admission:{status:'NO_PENDING_JOB'}},
      delivery:{alive:true,heartbeat_fresh:true,heartbeat_at:1599,state:'RUNNING',active:1,concurrency:3},warnings:[]},
    {observed_at:1600,stale:false,runtime:null,delivery:null,warnings:[]},
  ]) {
    state.live_status=current; renderOverview();
    result.push({total:$('totalCapacity').textContent,flow:$('flowStatus').textContent,
      label:$('runtimeLabel').textContent,delivery:$('deliveryCapacity').textContent,
      worker:$('workers').children[0].children[1].textContent,
      running:$('runningJobs').textContent,warning:$('warnings').textContent});
  }
  process.stdout.write(JSON.stringify(result));
})();
"""
        result = subprocess.run([shutil.which("node"), "-"], input=harness + renderer + exercise,
                                capture_output=True, text=True, encoding="utf-8", timeout=10, check=True)
        fresh, stale, recovered, current, unavailable = json.loads(result.stdout)
        self.assertEqual(fresh["total"], "3 / 5")
        self.assertEqual(fresh["worker"], "saved running task")
        self.assertEqual(stale["total"], "— / 5")
        self.assertEqual(stale["worker"], "等待快照更新")
        self.assertEqual(stale["delivery"], "— / 3")
        self.assertIn("快照已过期", stale["label"])
        self.assertIn("快照已过期", stale["flow"])
        self.assertIn("刷新失败", stale["warning"])
        self.assertIn("数据采样", stale["refresh"])
        self.assertIn("已过期", stale["refresh"])
        self.assertEqual(recovered["total"], "3 / 5")
        self.assertEqual(recovered["worker"], "saved running task")
        self.assertEqual(current["total"], "1 / 5")
        self.assertEqual(current["delivery"], "1 / 3")
        self.assertEqual(current["running"], "0")
        self.assertIn("运行中", current["label"])
        self.assertIn("等待新材料", current["flow"])
        self.assertEqual(current["worker"], "等待快照更新")
        self.assertIn("历史快照已过期", current["warning"])
        self.assertNotIn("守护进程未运行", current["warning"])
        self.assertEqual(unavailable["running"], "—")
        self.assertIn("状态不可用", unavailable["label"])
        self.assertIn("状态不可用", unavailable["flow"])

    @unittest.skipUnless(
        shutil.which("node"), "Node is needed for the offline DOM test"
    )
    def test_worker_cards_follow_runtime_concurrency_up_to_one_hundred(self):
        page = (SCRIPTS / "kimi_scout_dashboard.html").read_text(encoding="utf-8")
        script = page.split("<script>", 1)[1].split("</script>", 1)[0]
        # Execute the actual overview renderer with a tiny DOM, without polling.
        overview = script.split("  function renderHistory() {", 1)[0]
        harness = """
const elements = new Map();
function element() {
  return {
    children: [], firstElementChild: {},
    append(...children) { this.children.push(...children); },
    replaceChildren(...children) { this.children = children; },
    addEventListener() {},
  };
}
global.document = {
  createElement: element,
  getElementById(id) {
    if (!elements.has(id)) elements.set(id, element());
    return elements.get(id);
  },
};
"""
        exercise = """
  function renderHistory() {}
  const observations = [];
  for (const count of [1, 8, 16, 32, 64, 100, 101]) {
    state = {
      summary: {counts: {RUNNING: count}},
      runtime: {concurrency: count, alive: true, state: "RUNNING"},
      jobs: Array.from({length: count}, (_, i) => ({
        id: String(i), name: "job-" + i, state: "RUNNING", started: i + 1,
      })),
    };
    renderOverview();
    const cards = elements.get("workers").children;
    observations.push({
      count: cards.length,
      last: cards.at(-1).children[1].textContent,
      warning: elements.get("warnings").textContent,
    });
  }
  process.stdout.write(JSON.stringify(observations));
})();
"""
        result = subprocess.run(
            [shutil.which("node"), "-"],
            input=harness + overview + exercise,
            text=True,
            encoding="utf-8",
            capture_output=True,
            timeout=10,
            check=True,
        )
        values = json.loads(result.stdout)
        self.assertEqual([value["count"] for value in values], [1, 8, 16, 32, 64, 100, 100])
        self.assertEqual(values[2]["last"], "job-15")
        self.assertEqual(values[2]["warning"], "")
        self.assertEqual(values[3]["last"], "job-31")
        self.assertEqual(values[3]["warning"], "")
        self.assertEqual(values[4]["last"], "job-63")
        self.assertEqual(values[5]["last"], "job-99")
        self.assertEqual(values[5]["warning"], "")
        self.assertTrue(values[6]["warning"])

    def test_actual_usage_not_reservations_including_failed_answers(self):
        with scout.connect(self.root) as db:
            db.execute("UPDATE jobs SET state='FAILED',charge=30000")
        summary = self.inbox.state()["summary"]
        self.assertEqual(summary["reported_tokens"], 0)
        self.assertEqual(summary["reserved_tokens"], 30000)
        self.artifact(
            "answer",
            {
                "text": "invalid JSON",
                "usage": {
                    "total_tokens": 123,
                    "input_tokens": 100,
                    "output_tokens": 23,
                },
            },
        )
        summary = self.inbox.state()["summary"]
        self.assertEqual(summary["reported_tokens"], 123)
        self.assertEqual(summary["reserved_tokens"], 0)
        self.assertEqual(summary["usage_known_jobs"], 1)
        self.assertEqual(
            self.inbox.state()["activity"]["repos"][0]["reported_tokens"], 123
        )

    def test_activity_aggregates_beyond_display_limit_and_includes_empty_repos(self):
        now = 10000
        scout.write_json(self.root / "research.json", {
            "goals": [{"repo": "zero/repo"}, {"repo": "zero/repo"}]
        })
        with scout.connect(self.root) as db:
            db.execute("UPDATE jobs SET created=?", (now - 2000,))
            db.executemany(
                "INSERT INTO jobs (id,name,packet,state,created,started,finished,result) "
                "VALUES (?,?,?,?,?,?,?,?)",
                [
                    (
                        f"{index:024x}",
                        f"job-{index}",
                        json.dumps({
                            "repo": "many/jobs",
                            "research": {"stage": "reproduction_plan"},
                        }),
                        "REVIEW" if index == 0 else "FAILED" if index == 1 else "NO_LEAD",
                        now - 1000 + index,
                        now - 30,
                        now - 10,
                        json.dumps({"usage": {"total_tokens": 10}}),
                    )
                    for index in range(501)
                ],
            )
        with patch.object(dashboard.time, "time", return_value=now):
            state = self.inbox.state()
        self.assertEqual(len(state["jobs"]), 500)
        self.assertNotIn(self.job_id, {job["id"] for job in state["jobs"]})
        activity = state["activity"]
        self.assertEqual(activity["window_seconds"], 900)
        self.assertEqual(activity["observed_seconds"], 900)
        self.assertEqual(activity["completed"], 501)
        self.assertAlmostEqual(activity["completed_per_minute"], 33.4)
        self.assertEqual(activity["failed"], 1)
        self.assertEqual(activity["average_elapsed_seconds"], 20)
        self.assertEqual(activity["last_completion"], now - 10)
        self.assertEqual(activity["review_leaves"], 1)
        self.assertEqual(activity["reproduction_leaves"], 1)
        repos = {repo["repo"]: repo for repo in activity["repos"]}
        self.assertEqual(set(repos), {"a/b", "many/jobs", "zero/repo"})
        self.assertEqual(repos["a/b"]["pending"], 1)
        self.assertEqual(repos["many/jobs"]["total"], 501)
        self.assertEqual(repos["many/jobs"]["completed"], 501)
        self.assertEqual(repos["many/jobs"]["failed"], 1)
        self.assertEqual(repos["many/jobs"]["reported_tokens"], 5010)
        self.assertEqual(repos["many/jobs"]["review_leaves"], 1)
        self.assertEqual(repos["zero/repo"]["total"], 0)
        self.assertIsNone(repos["zero/repo"]["last_finished"])

    def test_state_does_not_expand_historical_evidence_packets(self):
        with scout.connect(self.root) as db:
            db.executemany(
                "INSERT INTO jobs (id,name,packet,state,created,result) "
                "VALUES (?,?,?,?,?,?)",
                [
                    (
                        f"{index + 1:024x}",
                        f"old-{index}",
                        json.dumps(
                            {
                                "repo": "old/repo",
                                "sources": [{"text": "x" * 1000}],
                            }
                        ),
                        "NO_LEAD",
                        index + 1,
                        json.dumps({"usage": {"total_tokens": 1}}),
                    )
                    for index in range(600)
                ],
            )
        with patch.object(
            self.inbox, "describe", wraps=self.inbox.describe
        ) as describe:
            state = self.inbox.state()
        self.assertEqual(describe.call_count, 500)
        self.assertEqual(state["summary"]["total_jobs"], 601)
        self.assertEqual(state["summary"]["reported_tokens"], 600)

    def test_stored_usage_skips_answer_artifact_reads(self):
        with scout.connect(self.root) as db:
            db.execute(
                "UPDATE jobs SET result=?",
                (json.dumps({"usage": {"total_tokens": 7}}),),
            )
        with patch.object(self.inbox, "artifact") as artifact:
            state = self.inbox.state()
        artifact.assert_not_called()
        self.assertEqual(state["summary"]["reported_tokens"], 7)
        self.assertEqual(state["activity"]["repos"][0]["reported_tokens"], 7)

    def test_activity_leaf_exclusion_uses_children_in_every_state(self):
        child_id = scout.enqueue(self.root, {
            **self.packet,
            "name": "cross-repo child",
            "repo": "child/repo",
            "research": {
                "parent_job_id": self.job_id,
                "stage": "reproduction_plan",
            },
        })
        with scout.connect(self.root) as db:
            db.execute("UPDATE jobs SET state='REVIEW' WHERE id=?", (self.job_id,))
        for child_state in ("PENDING", "RUNNING", "FAILED", "NO_LEAD", "REVIEW"):
            with self.subTest(state=child_state):
                with scout.connect(self.root) as db:
                    db.execute("UPDATE jobs SET state=? WHERE id=?", (child_state, child_id))
                activity = self.inbox.state()["activity"]
                expected = int(child_state == "REVIEW")
                self.assertEqual(activity["review_leaves"], expected)
                self.assertEqual(activity["reproduction_leaves"], expected)
                self.assertEqual(activity["repos"][0]["review_leaves"], 0)
        scout.enqueue(self.root, {
            **self.packet,
            "name": "pending grandchild",
            "research": {"parent_job_id": child_id},
        })
        self.assertEqual(self.inbox.state()["activity"]["review_leaves"], 0)

    def test_activity_recent_window_boundaries_and_last_completion(self):
        now = 10000
        with scout.connect(self.root) as db:
            db.execute(
                "UPDATE jobs SET state='FAILED',created=?,started=?,finished=?",
                (now - 2000, now - 920, now - 900),
            )
        with patch.object(dashboard.time, "time", return_value=now):
            activity = self.inbox.state()["activity"]
        self.assertEqual(activity["completed"], 1)
        self.assertEqual(activity["failed"], 1)
        self.assertEqual(activity["average_elapsed_seconds"], 20)
        for finished in (now - 901, now + 1):
            with self.subTest(finished=finished):
                with scout.connect(self.root) as db:
                    db.execute("UPDATE jobs SET finished=?", (finished,))
                with patch.object(dashboard.time, "time", return_value=now):
                    activity = self.inbox.state()["activity"]
                self.assertEqual(activity["completed"], 0)
                self.assertEqual(activity["completed_per_minute"], 0)
                self.assertEqual(activity["failed"], 0)
                self.assertIsNone(activity["average_elapsed_seconds"])
                self.assertEqual(activity["last_completion"], finished)

    def test_activity_short_observation_and_empty_inbox(self):
        now = 10000
        with scout.connect(self.root) as db:
            db.execute(
                "UPDATE jobs SET state='NO_LEAD',created=?,started=?,finished=?",
                (now - 30, now - 10, now - 5),
            )
        with patch.object(dashboard.time, "time", return_value=now):
            activity = self.inbox.state()["activity"]
        self.assertEqual(activity["observed_seconds"], 30)
        self.assertEqual(activity["completed_per_minute"], 2)
        for created in (now, now + 1):
            with self.subTest(created=created):
                with scout.connect(self.root) as db:
                    db.execute("UPDATE jobs SET created=?", (created,))
                with patch.object(dashboard.time, "time", return_value=now):
                    activity = self.inbox.state()["activity"]
                self.assertEqual(activity["observed_seconds"], 0)
                self.assertEqual(activity["completed_per_minute"], 0)
        with scout.connect(self.root) as db:
            db.execute("DELETE FROM jobs")
        with patch.object(dashboard.time, "time", return_value=now):
            activity = self.inbox.state()["activity"]
        self.assertEqual(activity["observed_seconds"], 0)
        self.assertEqual(activity["completed"], 0)
        self.assertEqual(activity["completed_per_minute"], 0)
        self.assertEqual(activity["repos"], [])
        self.assertIsNone(activity["average_elapsed_seconds"])
        self.assertIsNone(activity["last_completion"])

    def test_legacy_prompts_are_explicitly_reconstructed(self):
        detail = self.inbox.detail(self.job_id)
        self.assertTrue(detail["prompt_reconstructed"])
        self.assertIsNone(self.inbox.state()["research"])
        for key in ("stage", "parent_job_id", "root_job_id"):
            self.assertIsNone(detail["job"][key])
        self.artifact("request", {"prompt": "exact saved prompt"})
        detail = self.inbox.detail(self.job_id)
        self.assertFalse(detail["prompt_reconstructed"])
        self.assertEqual(detail["prompt"], "exact saved prompt")

    def test_research_snapshot_and_review_chain_counts_are_read_only(self):
        snapshot = {
            "enabled": True,
            "objective": "Investigate public source evidence",
            "phase": "WAITING_FOR_NEW_EVIDENCE",
            "updated_at": time.time(),
            "queue_target": 24,
            "queued": 3,
            "followups_created": 2,
            "discovery_created": 1,
            "scanned_sources": 7,
            "next_scan_at": time.time() + 600,
            "last_error": None,
            "goals": [
                {"repo": "a/b", "scanned_sources": 7, "available_sources": 10, "issue_page": 2}
            ],
        }
        scout.write_json(self.root / "research.json", snapshot)
        child = {
            **self.packet,
            "name": "follow up source",
            "research": {
                "stage": "source_followup",
                "parent_job_id": self.job_id,
                "root_job_id": self.job_id,
                "depth": 1,
                "objective": snapshot["objective"],
            },
        }
        child_id = scout.enqueue(self.root, child)
        with scout.connect(self.root) as db:
            db.execute("UPDATE jobs SET state='REVIEW'")
        before = (self.root / "research.json").read_bytes()
        state = self.inbox.state()
        self.assertEqual(state["research"], snapshot)
        self.assertEqual(state["summary"]["total_jobs"], 2)
        self.assertEqual(state["summary"]["counts"]["REVIEW"], 2)
        self.assertEqual(state["summary"]["candidate_roots"], 1)
        detail = self.inbox.detail(child_id)
        for key in ("stage", "parent_job_id", "root_job_id"):
            self.assertEqual(detail["job"][key], child["research"][key])
        self.assertEqual(before, (self.root / "research.json").read_bytes())

    def test_research_snapshot_is_optional_and_confined(self):
        self.assertIsNone(self.inbox.state()["research"])
        snapshot = self.root / "research.json"
        for content in ("{", "[]", "null", "{}"):
            with self.subTest(content=content):
                snapshot.write_text(content, encoding="utf-8")
                self.assertIsNone(self.inbox.state()["research"])
        snapshot.unlink()
        with tempfile.TemporaryDirectory() as other:
            secret = Path(other) / "provider.json"
            secret.write_text('{"private":"never"}', encoding="utf-8")
            try:
                snapshot.symlink_to(secret)
            except OSError:
                self.skipTest("Symlinks require privileges on this Windows account")
            self.assertIsNone(self.inbox.state()["research"])

    def test_delivery_snapshot_is_optional_and_size_bounded(self):
        self.assertIsNone(self.inbox.state()["delivery"])
        directory = self.root / "delivery"
        directory.mkdir()
        snapshot = directory / "runtime.json"
        for content in ("{", "[]", "null", "{}"):
            with self.subTest(content=content):
                snapshot.write_text(content, encoding="utf-8")
                self.assertIsNone(self.inbox.state()["delivery"])
        snapshot.write_text('{"state":"RUNNING"}', encoding="utf-8")
        with patch.object(dashboard, "MAX_FILE_BYTES", 4):
            self.assertIsNone(self.inbox.state()["delivery"])

    def test_delivery_snapshot_cannot_follow_a_directory_outside_root(self):
        with tempfile.TemporaryDirectory() as other:
            (Path(other) / "runtime.json").write_text(
                '{"private":"never"}', encoding="utf-8"
            )
            try:
                (self.root / "delivery").symlink_to(other, target_is_directory=True)
            except OSError:
                self.skipTest("Symlinks require privileges on this Windows account")
            self.assertIsNone(self.inbox.state()["delivery"])
            self.assertIsNone(self.inbox.state()["delivery_gpu"])

    def test_gpu_delivery_snapshot_is_optional_read_only_historical_evidence(self):
        self.assertIsNone(self.inbox.state()["delivery_gpu"])
        path = self.root / "delivery" / "gpu-latest.json"
        path.parent.mkdir()
        for content in ("{", "[]", "null", "{}"):
            with self.subTest(content=content):
                path.write_text(content, encoding="utf-8")
                self.assertIsNone(self.inbox.state()["delivery_gpu"])
        snapshot = {
            "at": 1, "repo": "a/b", "lead_id": self.job_id, "gpu_uuid": "GPU-test",
            "baseline_exit": 1, "candidate_exit": 0, "tests_run": 2,
            "cleanup_ok": True, "scope": "adapted single-module, not PR ready",
        }
        scout.write_json(path, snapshot)
        before = path.read_bytes()
        with patch.object(dashboard.time, "time", return_value=100000):
            state = self.inbox.state()
        self.assertEqual(state["delivery_gpu"], snapshot)
        self.assertIsNone(state["delivery"])
        self.assertEqual(state["summary"]["counts"], {"PENDING": 1})
        self.assertEqual(path.read_bytes(), before)
        with patch.object(dashboard, "MAX_FILE_BYTES", 4):
            self.assertIsNone(self.inbox.state()["delivery_gpu"])

    def test_delivery_snapshot_is_read_only_and_separate_from_search(self):
        now = 10000
        path = self.root / "delivery" / "runtime.json"
        path.parent.mkdir()
        snapshot = {
            "pid": 123, "state": "RUNNING", "heartbeat_at": now - 5,
            "concurrency": 4, "execution_concurrency": 2, "active": 2,
            "counts": {"REPRODUCED": 1, "NO_BUG": 1}, "reported_tokens": 987,
            "jobs": [None] + [{"id": str(index)} for index in range(21)],
        }
        scout.write_json(path, snapshot)
        before = path.read_bytes()
        with (
            patch.object(dashboard.time, "time", return_value=now),
            patch.object(dashboard, "process_alive", side_effect=lambda pid: pid == 123),
        ):
            state = self.inbox.state()
        delivery = state["delivery"]
        self.assertTrue(delivery["alive"])
        self.assertTrue(delivery["heartbeat_fresh"])
        self.assertEqual(delivery["jobs"], [{"id": str(index)} for index in range(20)])
        self.assertEqual(delivery["counts"], snapshot["counts"])
        self.assertEqual(delivery["concurrency"], 4)
        self.assertEqual(delivery["execution_concurrency"], 2)
        self.assertEqual(state["summary"]["counts"], {"PENDING": 1})
        self.assertEqual(state["summary"]["reported_tokens"], 0)
        self.assertEqual(path.read_bytes(), before)
        for alive, status, heartbeat, expected_status, fresh in (
            (False, "RUNNING", now, "OFFLINE", True),
            (False, "STOPPED", now, "STOPPED", True),
            (True, "RUNNING", now - 181, "RUNNING", False),
            (True, "RUNNING", now + 1, "RUNNING", False),
            (True, "RUNNING", "invalid", "RUNNING", False),
        ):
            with self.subTest(alive=alive, status=status, heartbeat=heartbeat):
                scout.write_json(path, {
                    **snapshot, "state": status, "heartbeat_at": heartbeat,
                    "jobs": "invalid",
                })
                with (
                    patch.object(dashboard.time, "time", return_value=now),
                    patch.object(dashboard, "process_alive", return_value=alive),
                ):
                    delivery = self.inbox.state()["delivery"]
                self.assertEqual(delivery["state"], expected_status)
                self.assertEqual(delivery["heartbeat_fresh"], fresh)
                self.assertEqual(delivery["jobs"], [])

    @unittest.skipUnless(shutil.which("node"), "Node is needed for the offline DOM test")
    def test_total_capacity_counts_only_confirmed_active_pipeline_tasks(self):
        page = (SCRIPTS / "kimi_scout_dashboard.html").read_text(encoding="utf-8")
        self.assertIn("总在途任务 / 总配置槽位 · 搜索 + 复现", page)
        self.assertIn("环境受限（ENVIRONMENT_BLOCKED）不等于缺少 GPU", page)
        script = page.split("<script>", 1)[1].split("</script>", 1)[0]
        overview = script.split("  function renderHistory() {", 1)[0]
        harness = """
const elements = new Map();
function element() {
  return {
    children: [],
    append(...children) { this.children.push(...children); },
    replaceChildren(...children) { this.children = children; },
    addEventListener() {},
  };
}
global.document = {
  createElement: element,
  getElementById(id) {
    if (!elements.has(id)) elements.set(id, element());
    return elements.get(id);
  },
};
"""
        exercise = """
  const search = {concurrency: 4, alive: true, heartbeat_at: 995, state: "RUNNING"};
  const delivery = {
    concurrency: 12, active: 12, alive: true, heartbeat_fresh: true, state: "RUNNING",
    execution_concurrency: 20, gpu_devices: Array(32).fill("GPU"),
    counts: {REPRODUCED: 100, REVIEW_READY: 100, ENVIRONMENT_BLOCKED: 100},
  };
  const observations = [];
  for (const [runtime, deliveryState] of [
    [search, delivery],
    [{...search, heartbeat_at: 819}, delivery],
    [search, {...delivery, alive: false}],
    [{...search, alive: false}, {...delivery, heartbeat_fresh: false}],
    [search, {...delivery, state: "STOPPED"}],
    [{...search, heartbeat_at: 1001}, delivery],
    [{...search, active: 1}, delivery],
    [search, null],
    [{...search, state: "STOPPED"}, delivery],
  ]) {
    state = {
      now: 1000, runtime, delivery: deliveryState,
      summary: {counts: {RUNNING: 3, REVIEW: 500}},
    };
    renderBriefing();
    observations.push({
      total: elements.get("totalCapacity").textContent,
      breakdown: elements.get("totalCapacityBreakdown").textContent,
      note: elements.get("totalCapacityNote").textContent,
    });
  }
  process.stdout.write(JSON.stringify(observations));
})();
"""
        result = subprocess.run(
            [shutil.which("node"), "-"], input=harness + overview + exercise,
            text=True, encoding="utf-8", capture_output=True, timeout=10, check=True,
        )
        observations = json.loads(result.stdout)
        self.assertEqual(
            [row["total"] for row in observations],
            ["15 / 16", "12 / 16", "3 / 16", "0 / 16", "3 / 16", "12 / 16",
             "13 / 16", "3 / 4", "12 / 16"],
        )
        self.assertEqual(observations[0]["breakdown"], "搜索 3 / 4 · 复现 12 / 12")
        self.assertEqual(observations[1]["breakdown"], "搜索 未确认 / 4 · 复现 12 / 12")
        self.assertEqual(observations[2]["breakdown"], "搜索 3 / 4 · 复现 未确认 / 12")
        self.assertEqual(observations[7]["breakdown"], "搜索 3 / 4 · 复现 暂无状态")
        for index in (1, 2, 3, 4, 5, 8):
            self.assertIn("仅合计已确认在途任务", observations[index]["note"])
        for row in observations:
            self.assertIn("待复核结果不占槽位", row["note"])
            self.assertIn("CPU 容器与 GPU 设备不另加槽位", row["note"])

    @unittest.skipUnless(shutil.which("node"), "Node is needed for the offline DOM test")
    def test_delivery_render_is_text_only_separate_and_honest_about_evidence(self):
        page = (SCRIPTS / "kimi_scout_dashboard.html").read_text(encoding="utf-8")
        script = page.split("<script>", 1)[1].split("</script>", 1)[0]
        overview = script.split("  function renderHistory() {", 1)[0]
        harness = """
const elements = new Map();
function element() {
  return {
    children: [], firstElementChild: {}, listeners: {},
    set innerHTML(value) { throw Error("HTML injection sink used"); },
    append(...children) { this.children.push(...children); },
    replaceChildren(...children) { this.children = children; },
    addEventListener(event, callback) { this.listeners[event] = callback; },
  };
}
global.document = {
  createElement: element,
  getElementById(id) {
    if (!elements.has(id)) elements.set(id, element());
    return elements.get(id);
  },
};
function collect(el) {
  return [el.textContent || "", ...el.children.map(collect)].join(" ");
}
"""
        exercise = """
  function renderHistory() {}
  let selected = null;
  function selectJob(id) { selected = id; }
  state = {
    now: 100000, summary: {counts: {}}, jobs: [],
    runtime: {concurrency: 12, alive: true, state: "RUNNING"},
    delivery_gpu: {
      at: 1, repo: "<script>gpu</script>", lead_id: "<img src=x>", gpu_uuid: "GPU-test",
      baseline_exit: 1, candidate_exit: 0, tests_run: 2, cleanup_ok: true,
      scope: "<b>adapted single-module</b>", active: 999,
    },
    delivery: {
      alive: true, heartbeat_fresh: true, state: "RUNNING", active: 2,
      concurrency: 4, execution_concurrency: 2, reported_tokens: 1234,
      counts: {PENDING: 3, REPRODUCED: 1, NO_BUG: 1},
      jobs: [
        {title: "<script>alert(1)</script>", repo: "<img src=x>",
         state: "REPRODUCED", reason: "<b>old fails/new passes</b>",
         owner_native_summary: {status: "<b>native pair</b>",
           discrimination: "baseline 6 failures; candidate 8 passes",
           claim_scope: "selected native modules, not serving",
           next_action: "human line review", candidate_commit: "b".repeat(40),
           artifacts: [{path: "PRIVATE-ARTIFACT-NOT-FOR-UI"}]},
         source_job_id: "a".repeat(24), tests_run: 2, baseline_exit: 1, candidate_exit: 0},
        {title: "judgment only", state: "NO_BUG", source_job_id: "javascript:alert(1)",
         owner_native_summary: {status: [], claim_scope: {bad: true}}},
        ...Array.from({length: 21}, (_, i) => ({id: "job-" + i, state: "PENDING"})),
      ],
    },
  };
  renderOverview();
  const rows = elements.get("deliveryJobs").children;
  rows[0].children.at(-1).listeners.click();
  const values = {
    hidden: elements.get("deliveryPanel").hidden,
    capacity: elements.get("deliveryCapacity").textContent,
    executions: elements.get("deliveryExecutionLimit").textContent,
    finderCount: elements.get("workers").children.length,
    finderHeading: elements.get("workersHeading").textContent,
    count: rows.length, first: collect(rows[0]), second: collect(rows[1]), selected,
    secondHasButton: rows[1].children.some(child => child.listeners.click),
    reproduced: elements.get("deliveryReproduced").textContent,
    gpuHidden: elements.get("deliveryGpuPanel").hidden,
    gpuTiming: elements.get("deliveryGpuTiming").textContent,
    gpuResult: elements.get("deliveryGpuResult").textContent,
    gpuSource: elements.get("deliveryGpuSource").textContent,
    gpuScope: elements.get("deliveryGpuScope").textContent,
    totalCapacity: elements.get("totalCapacity").textContent,
  };
  state.delivery.heartbeat_fresh = false;
  renderDelivery();
  values.staleCapacity = elements.get("deliveryCapacity").textContent;
  values.staleNote = elements.get("deliveryActivity").textContent;
  values.staleState = elements.get("deliveryState").textContent;
  values.nativeMalformed = [];
  for (const invalid of [null, [], "bad", {}, {status: []}]) {
    state.delivery.jobs[0].owner_native_summary = invalid;
    renderDelivery();
    values.nativeMalformed.push(collect(elements.get("deliveryJobs").children[0]));
  }
  state.delivery.jobs[0].owner_native_summary = {claim_scope: "x".repeat(10000),
    candidate_commit: "javascript:alert(1)"};
  renderDelivery();
  values.clippedNative = collect(elements.get("deliveryJobs").children[0]);
  state.delivery = null;
  renderDelivery();
  values.absentHidden = elements.get("deliveryPanel").hidden;
  values.gpuWithoutRuntimeHidden = elements.get("deliveryGpuPanel").hidden;
  state.delivery_gpu.at = 100001;
  state.delivery_gpu.cleanup_ok = false;
  renderDelivery();
  values.futureGpuTiming = elements.get("deliveryGpuTiming").textContent;
  values.failedGpuCleanup = elements.get("deliveryGpuResult").textContent;
  values.invalidGpuHidden = [];
  for (const invalid of [null, [], {}]) {
    state.delivery_gpu = invalid;
    renderDelivery();
    values.invalidGpuHidden.push(elements.get("deliveryGpuPanel").hidden);
  }
  process.stdout.write(JSON.stringify(values));
})();
"""
        result = subprocess.run(
            [shutil.which("node"), "-"], input=harness + overview + exercise,
            text=True, encoding="utf-8", capture_output=True, timeout=10, check=True,
        )
        values = json.loads(result.stdout)
        self.assertFalse(values["hidden"])
        self.assertEqual(values["capacity"], "2 / 4")
        self.assertEqual(values["executions"], "2")
        self.assertEqual(values["finderCount"], 12)
        self.assertEqual(values["finderHeading"], "搜索 / 反证槽位 · 12 并发")
        self.assertEqual(values["count"], 20)
        for literal in (
            "<script>alert(1)</script>", "<img src=x>", "<b>old fails/new passes</b>",
            "旧失败 / 新通过 · 待复核", "退出码 1 → 0", "测试数 2",
        ):
            self.assertIn(literal, values["first"])
        self.assertIn("仅有模型判断，尚无无缺陷证明", values["second"])
        for literal in (
            "Owner 原生验证摘要 · 历史记录，非 CI 或自动发布资格",
            "<b>native pair</b>", "baseline 6 failures; candidate 8 passes",
            "selected native modules, not serving", "human line review", "b" * 40,
        ):
            self.assertIn(literal, values["first"])
        self.assertNotIn("PRIVATE-ARTIFACT-NOT-FOR-UI", values["first"])
        self.assertNotIn("Owner 原生验证摘要", values["second"])
        for text in values["nativeMalformed"]:
            self.assertNotIn("Owner 原生验证摘要", text)
        self.assertIn(" [truncated]", values["clippedNative"])
        self.assertNotIn("x" * 513, values["clippedNative"])
        self.assertNotIn("javascript:alert(1)", values["clippedNative"])
        self.assertFalse(values["secondHasButton"])
        self.assertEqual(values["selected"], "a" * 24)
        self.assertEqual(values["reproduced"], "1")
        self.assertEqual(values["staleCapacity"], "— / 4")
        self.assertIn("不代表正在执行", values["staleNote"])
        self.assertEqual(values["staleState"], "心跳待确认")
        self.assertTrue(values["absentHidden"])
        self.assertFalse(values["gpuHidden"])
        self.assertFalse(values["gpuWithoutRuntimeHidden"])
        self.assertIn("历史结果，不代表正在执行", values["gpuTiming"])
        self.assertIn("27 时", values["gpuTiming"])
        self.assertEqual(values["gpuResult"], "退出码 1 → 0 · 测试数 2 · 资源清理：已确认")
        self.assertIn("<script>gpu</script>", values["gpuSource"])
        self.assertIn("<img src=x>", values["gpuSource"])
        self.assertIn("<b>adapted single-module</b>", values["gpuScope"])
        self.assertEqual(values["totalCapacity"], "2 / 16")
        self.assertIn("记录时间待确认", values["futureGpuTiming"])
        self.assertIn("资源清理：未完成", values["failedGpuCleanup"])
        self.assertEqual(values["invalidGpuHidden"], [True, True, True])

    def test_malformed_research_metadata_preserves_old_jobs(self):
        for metadata in (
            None, [], "invalid", {"root_job_id": ["not", "an", "id"]},
            {"parent_job_id": ["not", "an", "id"]},
        ):
            with self.subTest(metadata=metadata):
                with scout.connect(self.root) as db:
                    db.execute(
                        "UPDATE jobs SET state='REVIEW',packet=?",
                        (json.dumps({**self.packet, "research": metadata}),),
                    )
                self.assertEqual(self.inbox.state()["summary"]["candidate_roots"], 1)
                self.assertEqual(self.inbox.detail(self.job_id)["job"]["repo"], "a/b")

    def test_live_partial_and_malformed_file(self):
        with scout.connect(self.root) as db:
            db.execute("UPDATE jobs SET state='RUNNING',started=?", (time.time() - 10,))
        self.artifact(
            "live",
            {
                "text": "partial <script>alert(1)</script>",
                "phase": "streaming",
                "updated_at": time.time(),
                "unexpected": "not exposed",
            },
        )
        detail = self.inbox.detail(self.job_id)
        self.assertEqual(detail["live"]["phase"], "streaming")
        self.assertNotIn("unexpected", detail["live"])
        self.assertTrue(detail["job"]["has_live_output"])
        self.assertGreaterEqual(detail["job"]["elapsed_seconds"], 10)
        (self.root / "results" / f"{self.job_id}.live.json").write_text(
            "{", encoding="utf-8"
        )
        self.assertIsNone(self.inbox.detail(self.job_id)["live"])

    def test_live_failure_phase_only_exposes_known_enum(self):
        for phase in ("requesting", "streaming", "SECRET", None, {}):
            with self.subTest(phase=phase):
                self.artifact("live", {"text": "", "phase": "failed",
                                      "last_active_phase": phase, "headers": "SECRET"})
                live = self.inbox.detail(self.job_id)["live"]
                if phase in ("requesting", "streaming"):
                    self.assertEqual(live["last_active_phase"], phase)
                else:
                    self.assertNotIn("last_active_phase", live)
                self.assertNotIn("SECRET", json.dumps(live))

    @unittest.skipUnless(shutil.which("node"), "Node needed for actual detail renderer")
    def test_actual_detail_renderer_displays_backend_stage_without_guessing(self):
        page = (SCRIPTS / "kimi_scout_dashboard.html").read_text(encoding="utf-8")
        script = page.split("  function backendProgressLabel", 1)[1].split(
            "  async function getJSON", 1)[0]
        harness = r"""
const elements = new Map();
function node(tag, cls, value) { return {tag, textContent:value || '', children:[],
 append(...v) {this.children.push(...v)}, replaceChildren(...v) {this.children=v},
 scrollHeight:0,scrollTop:0,clientHeight:0}; }
function $(id) {if (!elements.has(id)) elements.set(id,node('div'));return elements.get(id);}
function text(id,value) {$(id).textContent=value;}
const time=String,duration=String,number=String,stageLabel=String,plain=String;
function badge(){} function setNotice(){} function renderAnalysis(){} function renderRelatedWorkScope(){} function renderPacket(){} function renderOwnerAdvice(){} function renderOwnerReview(){}
let selectedId='a'.repeat(24),detail,detailNeedsRefresh=true,detailSignature='',detailObservedAt=0;
"""
        exercise = r"""
const observations=[];
for (const [state,live] of [
 ['RUNNING',{phase:'requesting'}],['RUNNING',{phase:'streaming'}],
 ['FAILED',{phase:'failed',last_active_phase:'requesting'}],
 ['FAILED',{phase:'failed',last_active_phase:'streaming'}],
 ['FAILED',{phase:'failed'}],['FAILED',{last_active_phase:'SECRET'}],
 ['REVIEW',{last_active_phase:'requesting'}]]) {
 renderDetail({job:{id:selectedId,state},live});
 observations.push($('detailMeta').children.filter(n=>n.children[0].textContent==='后端阶段')
   .map(n=>n.children[1].textContent));
}
const http=[];
for (const [state,status] of [['FAILED',500],['FAILED',429],['FAILED',200],
 ['FAILED',600],['FAILED','SECRET'],['FAILED',null],['FAILED',{}],['REVIEW',500]]) {
 renderDetail({job:{id:selectedId,state},provider_http_status:status});
 http.push($('detailMeta').children.filter(n=>n.children[0].textContent==='后端 HTTP 状态')
   .map(n=>n.children[1].textContent));
}
process.stdout.write(JSON.stringify({phases:observations,http}));
"""
        process = subprocess.run([shutil.which("node"), "-"],
            input=harness + "function backendProgressLabel" + script + exercise,
            text=True, encoding="utf-8", capture_output=True, timeout=10, check=True)
        output = json.loads(process.stdout)
        rows = output["phases"]
        self.assertEqual(rows[:4], [["等待后端响应流"], ["已取得响应流（正文可能尚未到达）"],
            ["取得响应流前中断（不证明服务端未处理）"], ["响应流建立后中断（不代表已有正文）"]])
        self.assertEqual(rows[4:], [[], [], []])
        self.assertEqual(output["http"], [["500"], ["429"], [], [], [], [], [], []])

    def test_detail_http_status_requires_matching_failed_provider_receipt(self):
        path = self.root / "results" / f"{self.job_id}.json"
        with scout.connect(self.root) as db:
            db.execute("UPDATE jobs SET state='FAILED'")
        base = {"job_id": self.job_id, "state": "FAILED",
                "failure_scope": "provider_or_infrastructure", "headers": "SECRET"}
        for status in (401, 429, 500, 502, True, 429.0, "500", 200, 600, None, {}):
            with self.subTest(status=status):
                scout.write_json(path, {**base, "provider_http_status": status})
                detail = self.inbox.detail(self.job_id)
                expected = status if type(status) is int and 400 <= status <= 599 else None
                self.assertEqual(detail["provider_http_status"], expected)
                self.assertNotIn("SECRET", json.dumps(detail))
        for change in ({"job_id": "b" * 24}, {"state": "REVIEW"},
                       {"failure_scope": "answer"}):
            scout.write_json(path, {**base, "provider_http_status": 500, **change})
            self.assertIsNone(self.inbox.detail(self.job_id)["provider_http_status"])
        scout.write_json(path, {**base, "provider_http_status": 500})
        with scout.connect(self.root) as db:
            db.execute("UPDATE jobs SET state='REVIEW'")
        self.assertIsNone(self.inbox.detail(self.job_id)["provider_http_status"])

    def test_dead_and_stale_runner_are_not_silently_running(self):
        scout.write_json(
            self.root / "runtime.json",
            {"pid": 123, "state": "RUNNING", "heartbeat_at": time.time() - 500},
        )
        with patch.object(dashboard, "process_alive", return_value=False):
            state = self.inbox.state()
            self.assertEqual(state["runtime"]["state"], "OFFLINE")
            self.assertTrue(state["warnings"])
        with patch.object(dashboard, "process_alive", return_value=True):
            self.assertIn("心跳", self.inbox.state()["warnings"][0])

    def test_reject_arbitrary_paths_and_symlink_escape(self):
        for value in ("../runtime.json", "1", "a" * 24 + "/secret", "a" * 23):
            with self.assertRaises(KeyError):
                self.inbox.detail(value)
        with tempfile.TemporaryDirectory() as other:
            path = Path(other) / "secret.json"
            path.write_text('{"private":"never"}', encoding="utf-8")
            self.assertEqual(dashboard.read_artifact(self.root, str(path)), {})
            link = self.root / "results" / f"{self.job_id}.answer.json"
            try:
                link.symlink_to(path)
            except OSError:
                return  # Some Windows accounts lack symlink privileges.
            self.assertEqual(self.inbox.artifact(self.job_id, "answer"), {})

    def test_live_http_reads_current_artifacts_without_history(self):
        scout.write_json(self.root / "provider.json", {"private": "never"})
        server = dashboard.make_server(self.root, port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        before = (self.root / "scout.sqlite").read_bytes()
        try:
            # Startup may project history. Polling this route must not touch
            # either the cached projection or SQL when that history is blocked.
            with patch.object(dashboard.Inbox, "cached_state", side_effect=AssertionError("history")), patch.object(
                dashboard.Inbox, "state", side_effect=AssertionError("history")
            ):
                for active in (2, 0):
                    scout.write_json(self.root / "runtime.json", {
                        "pid": os.getpid(), "state": "RUNNING", "active": active,
                        "heartbeat_at": time.time(),
                    })
                    with urlopen(base + "/api/live?runtime=provider.json", timeout=3) as response:
                        value = json.load(response)
                        self.assertEqual(response.headers["Cache-Control"], "no-store")
                        self.assertNotIn("Access-Control-Allow-Origin", response.headers)
                    self.assertEqual(value["runtime"]["active"], active)
                    self.assertTrue(value["runtime"]["alive"])
                    self.assertFalse(value["stale"])
                    self.assertNotIn("jobs", value)
                    self.assertNotIn("summary", value)
                    self.assertNotIn("never", json.dumps(value))
                (self.root / "runtime.json").unlink()
                with urlopen(base + "/api/live", timeout=3) as response:
                    self.assertIsNone(json.load(response)["runtime"])
                with urlopen(base + "/health", timeout=3) as response:
                    self.assertEqual(json.load(response), {"ok": True, "read_only": True})
            self.assertEqual(before, (self.root / "scout.sqlite").read_bytes())
        finally:
            server.shutdown()
            server.server_close()
            thread.join(3)

    def test_read_only_http_routes_headers_and_origin(self):
        scout.write_json(self.root / "research.json", {"enabled": True, "phase": "READY"})
        (self.root / "delivery").mkdir()
        scout.write_json(self.root / "delivery" / "runtime.json", {
            "state": "STOPPED", "concurrency": 4, "execution_concurrency": 2,
        })
        scout.write_json(self.root / "provider.json", {"private": "never"})
        server = dashboard.make_server(self.root, port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        try:
            with urlopen(base + "/api/state", timeout=3) as response:
                self.assertEqual(response.headers["Cache-Control"], "no-store")
                self.assertNotIn("Access-Control-Allow-Origin", response.headers)
                state = json.load(response)
                self.assertEqual(state["summary"]["total_jobs"], 1)
                self.assertEqual(state["research"], {"enabled": True, "phase": "READY"})
                self.assertEqual(state["delivery"]["state"], "STOPPED")
                self.assertFalse(state["delivery"]["alive"])
                self.assertEqual(state["delivery"]["execution_concurrency"], 2)
                self.assertFalse(state["snapshot"]["stale"])
                self.assertFalse(state["snapshot"]["refresh_failed"])
                self.assertGreaterEqual(state["snapshot"]["served_at"], state["now"])
                self.assertGreaterEqual(state["snapshot"]["age_seconds"], 0)
                self.assertNotIn("never", json.dumps(state))
            scout.write_json(self.root / "runtime.json", {
                "pid": os.getpid(), "state": "RUNNING", "active": 2, "heartbeat_at": time.time(),
            })
            with urlopen(base + "/api/state", timeout=3) as response:
                current = json.load(response)
                self.assertEqual(current["runtime"], state["runtime"])  # same historical cache
                self.assertEqual(current["live_status"]["runtime"]["pid"], os.getpid())
                self.assertEqual(current["live_status"]["runtime"]["active"], 2)
                self.assertTrue(current["live_status"]["runtime"]["alive"])
                self.assertFalse(current["live_status"]["stale"])
                self.assertNotIn("never", json.dumps(current))
            with urlopen(base + "/api/state?research=provider.json", timeout=3) as response:
                self.assertNotIn("never", response.read().decode("utf-8"))
            for path, headers, method, status in (
                ("/api/state", {"Host": "evil.example"}, "GET", 403),
                ("/api/state", {"Origin": "https://evil.example"}, "GET", 403),
                ("/api/live", {"Host": "evil.example"}, "GET", 403),
                ("/api/live", {"Origin": "https://evil.example"}, "GET", 403),
                ("/api/live", {}, "POST", 501),
                ("/api/jobs/../../config.toml", {}, "GET", 404),
                ("/runtime.json", {}, "GET", 404),
                ("/research.json", {}, "GET", 404),
                ("/delivery/runtime.json", {}, "GET", 404),
                ("/provider.json", {}, "GET", 404),
                ("/api/stop", {}, "POST", 501),
                ("/api/research", {}, "POST", 501),
                ("/api/delivery", {}, "POST", 501),
            ):
                with (
                    self.subTest(path=path, method=method),
                    self.assertRaises(HTTPError) as error,
                ):
                    urlopen(
                        Request(base + path, headers=headers, method=method), timeout=3
                    )
                self.assertEqual(error.exception.code, status)
            with urlopen(base + "/api/jobs/" + self.job_id, timeout=3) as response:
                self.assertEqual(json.load(response)["packet"], self.packet)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_explicit_lan_host_is_allowed_without_weakening_origin_check(self):
        server = dashboard.make_server(
            self.root,
            port=0,
            bind="0.0.0.0",
            allowed_hosts=("dashboard.internal:8767",),
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}/health"
        try:
            request = Request(
                base,
                headers={
                    "Host": "dashboard.internal:8767",
                    "Origin": "http://dashboard.internal:8767",
                },
            )
            with urlopen(request, timeout=3) as response:
                self.assertEqual(json.load(response), {"ok": True, "read_only": True})

            with self.assertRaises(HTTPError) as error:
                urlopen(
                    Request(
                        base,
                        headers={
                            "Host": "dashboard.internal:8767",
                            "Origin": "https://evil.example",
                        },
                    ),
                    timeout=3,
                )
            self.assertEqual(error.exception.code, 403)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_unknown_usage_never_invented(self):
        for value in (None, {}, {"total_tokens": True}, {"total_tokens": -1}):
            self.assertIsNone(dashboard.valid_usage(value))
        self.assertEqual(
            dashboard.valid_usage({"total_tokens": 0}), {"total_tokens": 0}
        )


if __name__ == "__main__":
    unittest.main()
