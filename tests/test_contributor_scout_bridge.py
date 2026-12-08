"""Offline bridge checks; real Scout lifecycle uses a fresh empty local inbox.

SCOUT_TEST_LIBRARY selects an explicit reviewed Scout scripts directory.
Otherwise use this checkout's scripts, then a sibling Scout checkout. The test
library needs Scout's current parser API for the legacy-parser fixture. No
provider, research feed, network, GPU or WSL is used.
"""

from contextlib import closing
import ast
import copy
import hashlib
import importlib.util
import inspect
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "skill/oss-contributor/scripts/scout_bridge.py"
SPEC = importlib.util.spec_from_file_location("contributor_scout_bridge", SCRIPT)
bridge = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bridge)
DEFAULT_LIBRARY = ROOT / "scripts" if (ROOT / "scripts/kimi_scout.py").is_file() else ROOT.parent / "scout/scripts"
LIBRARY = Path(os.environ.get("SCOUT_TEST_LIBRARY", str(DEFAULT_LIBRARY))).resolve()


@unittest.skipUnless((LIBRARY / "kimi_scout.py").is_file(), "requires a reviewed Scout library; set SCOUT_TEST_LIBRARY")
class ScoutBridgeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name).resolve()
        self.root = self.directory / "inbox"
        self.run_args = ["--kimi-python", sys.executable, "--hours", "0", "--max-jobs", "1", "--token-budget", "1024"]
        self.base = {"library": str(LIBRARY), "root": str(self.root), "python": sys.executable, "run_args": self.run_args}

    def call(self, action, **extra):
        return bridge.dispatch({**self.base, "action": action, **extra})

    def external(self, action, **extra):
        process = subprocess.run([sys.executable, "-B", str(SCRIPT)],
                                 input=json.dumps({**self.base, "action": action, **extra}),
                                 text=True, capture_output=True, cwd=self.directory, timeout=20)
        self.assertEqual(process.returncode, 0, process.stderr + process.stdout)
        return json.loads(process.stdout)["result"]

    def wait(self, state, timeout=15):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            value = self.call("status")
            if value["state"] == state:
                return value
            time.sleep(0.15)
        self.fail(f"did not reach {state}: {value}")

    def service(self):
        self.call("init")
        path = self.directory / "start-plan.json"
        plan = {"library": str(LIBRARY), "proof": str(self.directory / "startup.json"),
                "source_sha256": {name: bridge._sha(LIBRARY / name) for name in ("kimi_scout.py", "kimi_scout_research.py")},
                "argv": ["--root", str(self.root), "run", *self.run_args],
                "github_token_file": str(self.directory / "private-token-never-created")}
        path.write_text(json.dumps(plan), encoding="utf-8")
        python = Path(sys.executable).as_posix()
        self.service_info = {"Restart": "no", "MainPID": "0", "ActiveState": "inactive",
                             "ExecStart": f"{{ path={python} ; argv[]={python} -I -B {(LIBRARY / 'scout_runtime_entry.py').as_posix()} --plan {path.as_posix()} ; ignore_errors=no ; pid=0 ; code=exited ; status=0 }}"}
        mock = patch.object(bridge, "_systemctl", return_value=self.service_info)
        mock.start()
        self.addCleanup(mock.stop)
        return {"unit": "scout-test.service", "plan": str(path)}, path, plan

    def test_read_only_status_and_validation_do_not_create_state(self):
        self.assertEqual(self.call("status")["state"], "UNINITIALIZED")
        validated = self.call("validate")
        self.assertEqual(validated["argv"], ["--root", str(self.root), "run", *self.run_args])
        self.assertFalse(self.root.exists())
        self.call("init")
        before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in self.root.iterdir() if p.is_file()}
        result = self.call("status")
        self.assertEqual(result["runner_lock"], "MISSING")
        self.assertEqual(before, {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in self.root.iterdir() if p.is_file()})
        self.assertFalse((self.root / "runner.lock").exists())

    def test_real_empty_controller_lifecycle_and_unknown_charge_preserved(self):
        self.call("init")
        with closing(sqlite3.connect(self.root / "scout.sqlite")) as db:
            db.execute("INSERT INTO jobs(id,name,packet,state,created,started,charge) VALUES(?,?,?,'RUNNING',?,?,?)",
                       ("a" * 24, "interrupted fixture", "{}", time.time(), time.time(), 321))
            db.commit()
        try:
            # The actual bridge process exits before polling: its daemon must
            # survive the request transport, not merely a long-lived test import.
            start = self.external("start")
            self.assertEqual(start["state"], "STARTING")
            live = self.wait("RUNNING")
            self.assertEqual(live["runtime"]["daily_max_calls"], 1)
            self.assertEqual(live["runtime"]["daily_token_budget"], 1024)
            self.assertEqual(live["runtime"]["attempted_this_run"], 0)
            self.assertTrue(live["identity_matches"])
            with self.assertRaises(bridge.BridgeError):
                self.call("start")
            self.assertEqual(self.call("stop")["state"], "STOP_REQUESTED")
            self.wait("STOPPED")
            with self.assertRaises(bridge.BridgeError):
                self.call("start")
            self.external("start", resume=True)
            resumed = self.wait("RUNNING")
            self.assertNotEqual(resumed["startup"]["pid"], start["startup"]["pid"])
            with closing(sqlite3.connect(self.root / "scout.sqlite")) as db:
                row = db.execute("SELECT state,error,charge FROM jobs").fetchone()
            self.assertEqual(row, ("FAILED", "InterruptedPreviousRunner", 321))
            self.assertEqual(resumed["runtime"]["attempted_this_run"], 0)
        finally:
            self.call("stop")
            self.wait("STOPPED")

    def test_readers_and_submit_reuse_actual_queue(self):
        self.call("init")
        packet = {"name": "bounded owner input", "question": "check caller",
                  "sources": [{"url": "https://raw.githubusercontent.com/owner/repo/" + "a" * 40 + "/source.py", "text": "return value", "truncated": False}]}
        first = self.call("submit", packet=packet)
        second = self.call("submit", packet=packet)
        self.assertEqual(first, second)
        identity = first["source_id"]
        observed = self.call("inspect", source_ids=[identity])["records"][0]
        self.assertEqual(observed["state"], "PENDING")
        self.assertEqual(self.call("job", source_id=identity)["job"]["id"], identity)
        self.assertEqual(self.call("leads")["leads"], [])
        self.call("observations")
        knowledge = self.call("knowledge", query="production path", limit=2)
        with bridge._library(LIBRARY) as load:
            self.assertEqual(knowledge, load("knowledge_notes").search("production path", limit=2))
        self.assertFalse((self.root / "runtime.json").exists())

    def test_legacy_inspect_matches_current_helper_for_chains_markers_and_delivery(self):
        self.call("init")
        parent, stale = "f" * 24, "e" * 24
        rows = [(parent, "REVIEW", {"repo": "owner/repo", "focus_issue": 17, "research": {"depth": 0}}),
                (stale, "REVIEW", {"repo": "owner/repo", "research": {"depth": 1, "root_job_id": "stale-root"}})]
        rows += [(f"{index + 16:024x}", "FAILED" if index % 2 else "NO_LEAD", {"research": {"parent_job_id": parent}}) for index in range(35)]
        rows += [("d" * 24, "REVIEW", {"research": {"parent_job_id": f"{16:024x}"}})]
        with closing(sqlite3.connect(self.root / "scout.sqlite")) as db:
            for index, (identity, state, packet) in enumerate(rows):
                db.execute("INSERT INTO jobs(id,name,packet,state,created,finished) VALUES(?,?,?,?,?,?)",
                           (identity, identity, json.dumps(packet), state, index, index))
            db.execute("CREATE TABLE research_seen(key TEXT PRIMARY KEY, job TEXT)")
            db.execute("INSERT INTO research_seen VALUES(?,?)", ("followup:issue:owner/repo:17:1", f"{16:024x}"))
            db.execute("INSERT INTO research_seen VALUES(?,?)", ("followup:stale-root:2", "old-marker-not-a-linked-job"))
            db.commit()
        (self.root / "delivery").mkdir()
        delivery = self.root / "delivery/delivery.sqlite"
        with closing(sqlite3.connect(delivery)) as db:
            db.execute("CREATE TABLE delivery(id TEXT, state TEXT, source_job_id TEXT)")
            db.executemany("INSERT INTO delivery VALUES(?,?,?)", [("delivery-b", "OWNER_REVIEW", parent), ("delivery-a", "PR_OPEN", parent)])
            db.commit()
        paths = [self.root / "scout.sqlite", delivery]
        before = {str(path): bridge._sha(path) for path in paths}
        identities = [parent, stale, parent, "missing"]
        expected = self.call("inspect", source_ids=identities)
        actual = bridge._inspect_sources_compat(self.root, identities)
        self.assertEqual(actual, expected)
        self.assertEqual(actual["records"][0]["direct_followup_count"], 35)
        self.assertTrue(actual["records"][0]["followups_truncated"])
        self.assertEqual(len(actual["records"][0]["direct_followups"]), 32)
        self.assertEqual(actual["records"][1]["followup_marker"], {"key": "followup:stale-root:2", "recorded": True, "linked_source_job": None})
        self.assertEqual({str(path): bridge._sha(path) for path in paths}, before)
        # Only an absent selected-library helper activates compatibility.
        real_is_file = Path.is_file
        with patch.object(Path, "is_file", lambda path: False if path == LIBRARY / "scout_owner_intake.py" else real_is_file(path)):
            self.assertEqual(self.call("inspect", source_ids=identities), expected)
        with patch.object(bridge, "_inspect_sources_compat", side_effect=AssertionError("present helper must be reused")):
            self.assertEqual(self.call("inspect", source_ids=identities), expected)

    def test_legacy_inspect_missing_optional_tables_and_input_bounds(self):
        with self.assertRaises(ValueError):
            bridge._inspect_sources_compat(self.root, ["missing"])
        self.assertFalse(self.root.exists())
        self.call("init")
        self.assertEqual(bridge._inspect_sources_compat(self.root, ["missing"]), self.call("inspect", source_ids=["missing"]))
        for source_ids in ([], ["x"] * 101, ["x" * 129], [None]):
            with self.assertRaises(ValueError):
                bridge._inspect_sources_compat(self.root, source_ids)
        self.assertFalse((self.root / "delivery").exists())

    def owner_selection_fixture(self):
        """Keep real selector fixtures small; no provider or controller is started."""
        self.call("init")
        with closing(sqlite3.connect(self.root / "scout.sqlite")) as db:
            # Avoid WAL reader sidecars so byte snapshots measure fixture writes.
            db.execute("PRAGMA journal_mode=DELETE")
            for identity, state, finished, repo in (
                ("protected", "REVIEW", 30, "owner/project"),
                ("eligible", "REVIEW", 20, "owner/project"),
                ("context", "NEEDS_CONTEXT", 10, "owner/project"),
                ("other", "REVIEW", 40, "other/project"),
            ):
                packet = {"repo": repo, "research": {"stage": "reproduction_plan"},
                          "sources": [{"url": f"https://raw.githubusercontent.com/{repo}/{'a' * 40}/src/check.py",
                                       "text": "1: pass"}]}
                result = {"analysis": {"title": identity, "hypothesis": "Review " + identity}}
                db.execute("INSERT INTO jobs(id,name,packet,state,created,finished,result) VALUES(?,?,?,?,?,?,?)",
                           (identity, identity, json.dumps(packet), state, 1, finished, json.dumps(result)))
            db.commit()

    def owner_selection_snapshot(self):
        return {path.relative_to(self.root).as_posix(): path.read_bytes()
                for path in self.root.rglob("*") if path.is_file()}

    def test_owner_lead_selection_matches_real_selector_and_excludes_before_limit(self):
        self.owner_selection_fixture()
        before = self.owner_selection_snapshot()
        cases = (
            ({}, ["protected"]),
            ({"exclude_source_ids": ["protected"]}, ["eligible"]),
            ({"source_ids": ["eligible"]}, ["eligible"]),
            ({"source_ids": ["eligible"], "exclude_source_ids": ["eligible"]}, []),
        )
        for filters, identities in cases:
            with self.subTest(filters=filters):
                parameters = {"limit": 1, "repositories": ["owner/project"], **filters}
                with bridge._library(LIBRARY) as load:
                    expected = load("kimi_scout_delivery_source").select_leads(
                        self.root, owner_review=True, **parameters)
                actual = self.call("leads", **parameters)["leads"]
                self.assertEqual(actual, expected)
                self.assertEqual([row["id"] for row in actual], identities)
                self.assertEqual(self.owner_selection_snapshot(), before)

    def test_named_context_lead_preserves_state_and_owner_only_route(self):
        self.owner_selection_fixture()
        before = self.owner_selection_snapshot()
        parameters = {"limit": 1, "repositories": ["owner/project"], "source_ids": ["context"]}
        self.assertEqual(self.call("leads", **parameters)["leads"], [])
        parameters["include_needs_context"] = True
        with bridge._library(LIBRARY) as load:
            expected = load("kimi_scout_delivery_source").select_leads(
                self.root, owner_review=True, **parameters)
        actual = self.call("leads", **parameters)["leads"]
        self.assertEqual(actual, expected)
        self.assertEqual(len(actual), 1)
        self.assertEqual(actual[0]["id"], "context")
        self.assertEqual(actual[0]["owner_source_state"], "NEEDS_CONTEXT")
        self.assertEqual(actual[0]["verification_route"], "OWNER_REVIEW_ONLY")
        self.assertEqual(actual[0]["analysis"], {"title": "context", "hypothesis": "Review context"})
        self.assertEqual(self.call("leads", **parameters, exclude_source_ids=["context"])["leads"], [])
        self.assertEqual(self.owner_selection_snapshot(), before)

    def test_context_selection_rejects_implicit_or_bulk_ids_without_queue_changes(self):
        self.owner_selection_fixture()
        before = self.owner_selection_snapshot()
        for filters in ({}, {"source_ids": []}, {"source_ids": ["context", "eligible"]}):
            with self.subTest(filters=filters), self.assertRaisesRegex(ValueError, "context intake"):
                self.call("leads", include_needs_context=True, **filters)
            self.assertEqual(self.owner_selection_snapshot(), before)

    def test_service_configuration_cas_changes_only_argv_and_keeps_zero_caps(self):
        service, path, plan = self.service()
        configuration = self.call("configuration", service=service)
        desired = ["--kimi-python", sys.executable, "--hours", "0", "--max-jobs", "0", "--token-budget", "0"]
        changed = self.call("configure", service=service, run_args=desired,
                            expected_plan_sha256=configuration["plan_sha256"])
        self.assertEqual(changed["state"], "CONFIGURED_PENDING_RESTART")
        updated = json.loads(path.read_text())
        self.assertEqual({k: v for k, v in updated.items() if k != "argv"}, {k: v for k, v in plan.items() if k != "argv"})
        self.assertEqual(updated["argv"], ["--root", str(self.root), "run", *desired])
        self.assertEqual(self.call("configuration", service=service)["run_args"], desired)
        with self.assertRaises(bridge.BridgeError):
            self.call("configure", service=service, expected_plan_sha256=configuration["plan_sha256"])
        self.assertFalse((self.root / "runtime.json").exists())

    def test_service_uses_systemctl_not_detached_controller(self):
        service, path, plan = self.service()
        observations = []
        def systemctl(value, verb):
            observations.append(verb)
            return {**self.service_info, "MainPID": str(os.getpid()), "ActiveState": "active"}
        with patch.object(bridge, "_systemctl", side_effect=systemctl), patch.object(bridge.subprocess, "Popen", side_effect=AssertionError("must not replace service launcher")):
            result = self.call("start", service=service)
        self.assertEqual(observations, ["show", "start", "show"])
        self.assertEqual(result["startup"]["argv"], plan["argv"])
        self.assertEqual(result["startup"]["service"], service["unit"])
        self.assertEqual(path.read_text(), json.dumps(plan))

    def test_existing_supervised_runtime_is_bound_without_claiming_loaded_config(self):
        service, _, _ = self.service()
        bridge._write_json(self.root / "runtime.json", {"pid": os.getpid(), "state": "RUNNING", "heartbeat_at": time.time()})
        with patch.object(bridge, "_runner_lock", return_value="HELD"), patch.object(bridge, "_systemctl", return_value={**self.service_info, "MainPID": str(os.getpid()), "ActiveState": "active"}):
            result = self.call("status", service=service)
        self.assertEqual(result["state"], "RUNNING")
        self.assertTrue(result["supervisor_matches_runtime"])
        self.assertIsNone(result["desired_matches_startup"])
        self.assertIsNone(result["startup"])

    def test_wrong_unit_plan_never_starts_clears_stop_or_changes_configuration(self):
        service, path, plan = self.service()
        before = path.read_bytes()
        (self.root / "STOP").write_text("retained owner stop")
        # A string-prefix match would incorrectly accept this other plan.
        self.service_info["ExecStart"] = self.service_info["ExecStart"].replace(path.as_posix(), path.as_posix() + ".other")
        with patch.object(bridge, "_systemctl", return_value=self.service_info) as calls:
            status = self.call("configuration", service=service)
            self.assertFalse(status["service_binding"]["bound"])
            self.assertNotIn("ExecStart", json.dumps(status))
            with self.assertRaises(bridge.BridgeError):
                self.call("start", service=service, resume=True)
            with self.assertRaises(bridge.BridgeError):
                self.call("configure", service=service, expected_plan_sha256=bridge._sha(path))
        self.assertTrue(all(call.args[1] == "show" for call in calls.call_args_list))
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual((self.root / "STOP").read_text(), "retained owner stop")

    def test_selected_interpreter_symlink_is_not_replaced_by_its_target(self):
        alias = self.directory / ("selected-python.exe" if os.name == "nt" else "selected-python")
        try:
            alias.symlink_to(sys.executable)
        except OSError as error:
            self.skipTest(f"host cannot create interpreter symlink: {error.winerror if os.name == 'nt' else error.errno}")
        self.assertNotEqual(alias, alias.resolve())
        self.call("init")
        child = unittest.mock.Mock(pid=os.getpid())
        child.poll.return_value = 0

        def launch(command, **options):
            if os.name == "nt":
                Path(command[4]).write_text(json.dumps({"pid": child.pid, "parent_pid": os.getppid(),
                                                       "identity": bridge._process(child.pid)["identity"]}))
            return child

        with patch.object(bridge.subprocess, "Popen", side_effect=launch) as popen:
            result = self.call("start", python=str(alias))
        self.assertEqual(popen.call_args.args[0][0], str(alias))
        self.assertEqual(result["startup"]["python"], str(alias))

    @unittest.skipUnless(os.name == "nt", "Windows interpreter launcher")
    def test_launch_receipt_cannot_bind_an_unrelated_process_or_enable_retry(self):
        cases = {
            "unrelated": {"pid": 202, "parent_pid": 303, "identity": "unrelated"},
            "reused_pid": {"pid": os.getpid(), "parent_pid": os.getppid(), "identity": "stale"},
            "missing": None,
        }
        for name, report in cases.items():
            with self.subTest(name=name):
                self.root = self.directory / name
                self.base["root"] = str(self.root)
                self.call("init")
                child = unittest.mock.Mock(pid=os.getpid())
                child.poll.return_value = 0

                def launch(command, **options):
                    if report is not None:
                        Path(command[4]).write_text(json.dumps(report))
                    return child

                with patch.object(bridge.subprocess, "Popen", side_effect=launch) as popen:
                    with self.assertRaisesRegex(bridge.BridgeError, "inspect without retrying"):
                        self.call("start")
                    self.assertEqual(self.call("status")["state"], "UNKNOWN")
                    with self.assertRaisesRegex(bridge.BridgeError, "outcome is unknown"):
                        self.call("start")
                    self.assertEqual(popen.call_count, 1)

    def test_service_identity_mismatch_or_start_unknown_fails_closed(self):
        service, path, plan = self.service()
        plan["source_sha256"]["kimi_scout.py"] = "0" * 64
        path.write_text(json.dumps(plan))
        with self.assertRaises(bridge.BridgeError):
            self.call("configuration", service=service)
        bridge._write_json(self.root / "contributor-start.json", {"phase": "REQUESTED", "pid": None})
        self.assertEqual(self.call("status")["state"], "UNKNOWN")
        with self.assertRaises(bridge.BridgeError):
            self.call("start", resume=True)

    def test_model_key_not_returned_and_stdin_and_injected_transport_match(self):
        config = self.directory / "backend.json"
        config.write_text(json.dumps({"endpoint": "https://example.invalid/v1", "model": "cheap-test", "alias": "test", "api_key": "private-marker-never-return"}))
        request = {**self.base, "action": "configuration", "run_args": self.run_args + ["--openai-backend-config", str(config)]}
        raw = json.dumps(request)
        commands = [[sys.executable, "-B", str(SCRIPT)], [sys.executable, "-B", "-"]]
        inputs = [raw, "_SCOUT_REQUEST_JSON = " + repr(raw) + "\n" + SCRIPT.read_text(encoding="utf-8")]
        outputs = []
        for command, input_text in zip(commands, inputs):
            process = subprocess.run(command, input=input_text, text=True, capture_output=True, cwd=self.directory, timeout=20)
            self.assertEqual(process.returncode, 0, process.stderr + process.stdout)
            self.assertNotIn("private-marker-never-return", process.stdout + process.stderr)
            outputs.append(json.loads(process.stdout))
        self.assertEqual(outputs[0], outputs[1])
        self.assertEqual(outputs[0]["result"]["model"]["model"], "cheap-test")
        self.assertFalse(self.root.exists())

    def test_unicode_protocol_preserves_query_under_ascii_and_gbk(self):
        query = "缓冲区导出 生命周期"
        raw = json.dumps({**self.base, "action": "knowledge", "query": query, "limit": 1})
        transports = [([sys.executable, "-B", str(SCRIPT)], raw),
                      ([sys.executable, "-B", "-"], "_SCOUT_REQUEST_JSON = " + repr(raw) + "\n" + SCRIPT.read_text(encoding="utf-8"))]
        for encoding in ("ascii", "gbk"):
            for command, input_text in transports:
                with self.subTest(encoding=encoding, transport=command[-1]):
                    process = subprocess.run(command, input=input_text.encode("utf-8"), capture_output=True,
                                             cwd=self.directory, env={**os.environ, "PYTHONIOENCODING": encoding}, timeout=20)
                    self.assertEqual(process.returncode, 0, process.stderr)
                    output = json.loads(process.stdout.decode("ascii"))
                    self.assertTrue(output["ok"])
                    self.assertEqual(output["result"]["query"], query)
        self.assertFalse(self.root.exists())

    def test_legacy_inline_parser_reuses_actual_defaults_and_guards_without_main(self):
        with bridge._library(LIBRARY) as load:
            controller = load("kimi_scout")
            parser = ast.parse(inspect.getsource(controller.build_parser)).body[0]
            checks = ast.parse(inspect.getsource(controller.validate_run_args)).body[0]
            skeleton = ast.parse("def main(argv=None):\n    args = parser.parse_args(argv)\n    args.root = args.root.resolve()\n    try:\n        if args.action == 'init':\n            initialize(args.root)\n        else:\n            args.return_summary_only = True\n            result = run(args)\n        print(dumps(result))\n        return 0\n    except Exception as error:\n        print(str(error))\n        return 1\n").body[0]
            guards = [copy.deepcopy(n) for n in checks.body if isinstance(n, ast.If)]
            skeleton.body[2].body[0].orelse[:0] = guards
            skeleton.body[:0] = copy.deepcopy(parser.body[:-1])
            fixture = self.directory / "legacy_controller.py"
            fixture.write_text(ast.unparse(ast.fix_missing_locations(skeleton)), encoding="utf-8")
            namespace = dict(controller.__dict__)
            no_run = unittest.mock.Mock(side_effect=AssertionError("validation executed main/runtime"))
            namespace.update(run=no_run, initialize=no_run)
            exec(compile(fixture.read_text(), str(fixture), "exec"), namespace)
            legacy = SimpleNamespace(main=namespace["main"])
            common = ["--root", str(self.root), "run", "--kimi-python", sys.executable]
            for extra in ([], ["--hours", "0", "--max-jobs", "0", "--token-budget", "0"], ["--concurrency", "17", "--openai-backend-config", str(self.directory / "unread-private-config")]):
                self.assertEqual(vars(bridge._validate(legacy, common + extra)), vars(controller.validate_cli_args(common + extra)))
            for extra in (["--hours", "169"], ["--token-budget", "1"], ["--timeout", "14"], ["--research", "not-read.json", "--once"]):
                with self.assertRaises(ValueError):
                    bridge._validate(legacy, common + extra)
                with self.assertRaises(ValueError):
                    controller.validate_cli_args(common + extra)
            no_run.assert_not_called()
            self.assertFalse(self.root.exists())
            # A later deployment can add a real guard outside the known try.
            # Never silently drop that guard while extracting the old parser.
            changed = copy.deepcopy(skeleton)
            parse_index = next(index for index, node in enumerate(changed.body)
                               if isinstance(node, ast.Assign) and ast.unparse(node).startswith("args = parser.parse_args("))
            changed.body.insert(parse_index + 1, ast.parse("if args.hours > 5:\n    raise ValueError('new deployment limit')").body[0])
            fixture.write_text(ast.unparse(ast.fix_missing_locations(changed)), encoding="utf-8")
            exec(compile(fixture.read_text(), str(fixture), "exec"), namespace)
            with self.assertRaisesRegex(ValueError, "new deployment limit"):
                namespace["main"](common + ["--hours", "6"])
            with self.assertRaises(bridge.BridgeError):
                bridge._validate(SimpleNamespace(main=namespace["main"]), common + ["--hours", "6"])
            no_run.assert_not_called()
            for field in ("orelse", "finalbody"):
                changed = copy.deepcopy(skeleton)
                action_try = next(node for node in changed.body if isinstance(node, ast.Try))
                setattr(action_try, field, [ast.Pass()])
                fixture.write_text(ast.unparse(ast.fix_missing_locations(changed)), encoding="utf-8")
                exec(compile(fixture.read_text(), str(fixture), "exec"), namespace)
                with self.assertRaises(bridge.BridgeError):
                    bridge._validate(SimpleNamespace(main=namespace["main"]), common)
            skeleton.body.insert(0, ast.Expr(value=ast.Call(func=ast.Name(id="initialize", ctx=ast.Load()), args=[ast.Constant("must-not-run")], keywords=[])))
            fixture.write_text(ast.unparse(ast.fix_missing_locations(skeleton)), encoding="utf-8")
            exec(compile(fixture.read_text(), str(fixture), "exec"), namespace)
            with self.assertRaises(bridge.BridgeError):
                bridge._validate(SimpleNamespace(main=namespace["main"]), common)
            no_run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
