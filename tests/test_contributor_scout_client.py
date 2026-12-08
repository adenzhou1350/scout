"""Scout client contracts without live services, providers, or network calls.

Optional offline integration checks use SCOUT_TEST_LIBRARY, then this checkout's
scripts, then a sibling Scout checkout. Set the variable to select a reviewed
runtime explicitly; pure transport/profile tests need no Scout installation.
"""

import ast
from contextlib import redirect_stdout
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "skill/oss-contributor/scripts/scout_client.py"
SPEC = importlib.util.spec_from_file_location("contributor_scout_client", SCRIPT)
client = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(client)
DEFAULT_LIBRARY = ROOT / "scripts" if (ROOT / "scripts/kimi_scout.py").is_file() else ROOT.parent / "scout/scripts"
LIBRARY = Path(os.environ.get("SCOUT_TEST_LIBRARY", str(DEFAULT_LIBRARY))).resolve()


class ContributorScoutClientTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="scout client ")
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.path = self.directory / "private profile.json"
        self.profile = {
            "version": 1,
            "transport": "local",
            "python": sys.executable,
            "library": str(self.directory / "explicit library"),
            "root": str(self.directory / "private runtime"),
            "run_args": ["--kimi-python", sys.executable, "--hours", "0",
                         "--max-jobs", "12", "--token-budget", "200000"],
        }

    def save_profile(self, profile=None):
        profile = self.profile if profile is None else profile
        self.path.write_text(json.dumps(profile), encoding="utf-8")
        return self.path.read_bytes()

    def response(self, value, code=0, stderr="", *, raw=False):
        envelope = value if raw else {"ok": True, "result": value}
        return subprocess.CompletedProcess(["unused"], code, json.dumps(envelope), stderr)

    def call_main(self, *arguments):
        output = io.StringIO()
        with redirect_stdout(output):
            code = client.main(["--profile", str(self.path), *arguments])
        return code, json.loads(output.getvalue())

    def test_default_profile_is_external_and_environment_precedence_is_explicit(self):
        codex = self.directory / "codex home"
        explicit = self.directory / "selected.json"
        with patch.dict(os.environ, {"CODEX_HOME": str(codex),
                                    "OSS_CONTRIBUTOR_SCOUT_PROFILE": str(explicit)}):
            self.assertEqual(client.default_profile(), explicit)
        with patch.dict(os.environ, {"CODEX_HOME": str(codex),
                                    "OSS_CONTRIBUTOR_SCOUT_PROFILE": ""}):
            self.assertEqual(client.default_profile(), codex / "oss-contributor/scout.json")
        with patch.dict(os.environ, {"CODEX_HOME": "", "OSS_CONTRIBUTOR_SCOUT_PROFILE": ""}), \
                patch.object(client.Path, "home", return_value=self.directory):
            self.assertEqual(client.default_profile(), self.directory / ".codex/oss-contributor/scout.json")
        self.assertFalse(self.path.exists())

    def test_invalid_profiles_reject_credentials_shell_hosts_and_implicit_paths(self):
        cases = [
            dict(self.profile, api_key="not-a-real-key"),
            dict(self.profile, token="not-a-real-token"),
            dict(self.profile, python="python"),
            dict(self.profile, root="relative"),
            dict(self.profile, run_args="--hours 0"),
            dict(self.profile, run_args=["--hours", 0]),
            dict(self.profile, run_args=["bad\0argument"]),
            dict(self.profile, ssh={"host": "example"}),
            dict(self.profile, transport="ssh", ssh={"host": "example", "password": "not-real"}),
            dict(self.profile, transport="ssh", ssh={"host": "example -oProxyCommand=anything"}),
            dict(self.profile, transport="ssh", ssh={"host": "-oProxyCommand=anything"}),
            dict(self.profile, service={"unit": "a.service; anything", "plan": "/private/plan.json"}),
        ]
        for profile in cases:
            with self.subTest(fields=list(profile)), self.assertRaises(ValueError):
                client.validate_profile(profile)

    def test_ssh_long_payload_is_stdin_data_and_remote_python_is_shell_quoted(self):
        profile = dict(self.profile, transport="ssh", python="/srv/cheap model's venv/bin/python",
                       library="/srv/scout/scripts", root="/srv/private scout",
                       ssh={"host": "owner@scout-alias", "config": str(self.directory / "ssh config")})
        value = "中文 '); raise RuntimeError('data only'); #\n" * 4000
        with patch.object(client.subprocess, "run", return_value=self.response({"state": "OBSERVED"})) as run:
            result = client.invoke(profile, "knowledge", query=value)
        self.assertEqual(result["state"], "OBSERVED")
        run.assert_called_once()
        argv = run.call_args.args[0]
        self.assertEqual(argv[:4], ["ssh", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes", "-oConnectTimeout=10"])
        self.assertEqual(argv[4:7], ["-F", profile["ssh"]["config"], "owner@scout-alias"])
        self.assertEqual(shlex.split(argv[-1]), [profile["python"], "-B", "-"])
        self.assertLess(sum(map(len, argv)), 2000)
        payload = run.call_args.kwargs["input"]
        self.assertGreater(len(payload), 32768)
        statements = ast.parse(payload).body
        self.assertEqual(len(statements), 2)
        self.assertIsInstance(statements[0], ast.Assign)
        request = json.loads(ast.literal_eval(statements[0].value))
        self.assertEqual(request["query"], value)
        self.assertEqual(request["root"], profile["root"])
        self.assertEqual(request["action"], "knowledge")
        self.assertNotIn("ssh", request)
        self.assertEqual(run.call_args.kwargs["timeout"], 45)

    def test_local_transport_preserves_json_and_does_not_use_a_shell(self):
        with patch.object(client.subprocess, "run", return_value=self.response({"state": "OBSERVED"})) as run:
            client.invoke(self.profile, "inspect", source_ids=["quoted ' identity"])
        argv = run.call_args.args[0]
        self.assertEqual(argv[:2], [sys.executable, "-B"])
        self.assertEqual(Path(argv[2]), SCRIPT.with_name("scout_bridge.py"))
        request = json.loads(run.call_args.kwargs["input"])
        self.assertEqual(request["source_ids"], ["quoted ' identity"])
        self.assertFalse(run.call_args.kwargs.get("shell", False))
        self.assertEqual(request["run_args"], self.profile["run_args"])

    def test_timeout_or_transport_failure_is_unknown_and_never_retried(self):
        for action in ("start", "stop", "configure", "submit", "status"):
            for error in (subprocess.TimeoutExpired("ssh", 45, stderr="private failure detail"),
                          OSError("private failure detail")):
                with self.subTest(action=action, error=type(error).__name__):
                    with patch.object(client.subprocess, "run", side_effect=error) as run:
                        result = client.invoke(self.profile, action)
                    run.assert_called_once()
                    self.assertEqual(result["state"], "UNKNOWN")
                    self.assertEqual(result["outcome_unknown"], action != "status")
                    self.assertNotIn("private failure detail", json.dumps(result))

    def test_invalid_or_nonzero_transport_output_cannot_be_reported_as_success(self):
        cases = [subprocess.CompletedProcess([], 0, "not JSON", "private stderr"),
                 self.response([], stderr="private stderr"),
                 self.response({"state": "STARTED"}, code=255, stderr="private stderr")]
        for response in cases:
            with self.subTest(code=response.returncode, stdout=response.stdout):
                with patch.object(client.subprocess, "run", return_value=response) as run:
                    result = client.invoke(self.profile, "start")
                run.assert_called_once()
                self.assertFalse(client.successful(result))
                self.assertTrue(result["outcome_unknown"])
                self.assertNotIn("private stderr", json.dumps(result))

    def test_actual_bridge_envelope_is_unwrapped_and_failures_stay_failures(self):
        validated = {"state": "VALIDATED", "run_args": self.profile["run_args"]}
        with patch.object(client.subprocess, "run", return_value=self.response(validated)):
            self.assertEqual(client.invoke(self.profile, "validate"), validated)
        with patch.object(client.subprocess, "run", return_value=self.response({"ok": False, "error": "Rejected"}, code=2, raw=True)):
            result = client.invoke(self.profile, "configure")
        self.assertEqual(result, {"state": "ERROR", "error": "Rejected"})
        self.assertFalse(client.successful(result))
        with patch.object(client.subprocess, "run", return_value=self.response([])):
            result = client.invoke(self.profile, "start")
        self.assertEqual(result["state"], "UNKNOWN")
        self.assertTrue(result["outcome_unknown"])

    def test_json_without_an_explicit_bridge_acknowledgement_is_unknown(self):
        malformed = [{}, {"state": "STARTING"}, {"ok": None}, {"ok": 0},
                     {"ok": 1, "result": {}}, {"ok": "true", "result": {}},
                     {"ok": True}, {"ok": True, "result": None},
                     {"ok": True, "result": []}]
        for action in ("start", "status"):
            for envelope in malformed:
                with self.subTest(action=action, envelope=envelope):
                    with patch.object(client.subprocess, "run", return_value=self.response(envelope, raw=True)) as run:
                        result = client.invoke(self.profile, action)
                    run.assert_called_once()
                    self.assertEqual(result["state"], "UNKNOWN")
                    self.assertEqual(result["error"], "InvalidBridgeResponse")
                    self.assertEqual(result["outcome_unknown"], action == "start")
                    self.assertFalse(client.successful(result))

    def test_option_changes_preserve_unselected_backend_scope_and_order(self):
        original = ["--kimi-python", sys.executable, "--research", "/private/scope.json",
                    "--remote-backend", "/private/transport.json", "--concurrency=2",
                    "--hours", "24", "--github-auth", "--token-budget", "200000"]
        before = list(original)
        result = client.replace_options(original, ["concurrency=4", "hours=0", "github_auth=false"])
        self.assertEqual(original, before)
        self.assertEqual(result, ["--kimi-python", sys.executable, "--research", "/private/scope.json",
                                  "--remote-backend", "/private/transport.json", "--token-budget", "200000",
                                  "--concurrency", "4", "--hours", "0"])
        for setting in ("root=/somewhere", "token-budget=", "github-auth=yes", "unknown=1"):
            with self.subTest(setting=setting), self.assertRaises(ValueError):
                client.replace_options(original, [setting])

    def test_neutral_interpreter_setting_replaces_both_spellings_for_old_runtimes(self):
        original = ["--python=/old/python", "--token-budget", "200000",
                    "--kimi-python", "/another/python", "--hours", "1"]
        for setting in ("python=/selected/python", "kimi-python=/selected/python"):
            with self.subTest(setting=setting):
                result = client.replace_options(original, [setting])
                self.assertEqual(result, ["--token-budget", "200000", "--hours", "1",
                                          "--kimi-python", "/selected/python"])

    def test_failed_validation_does_not_create_or_replace_a_bound_profile(self):
        self.save_profile()
        before = self.path.read_bytes()
        invalid = {"state": "ERROR", "error": "InvalidRunArguments"}
        with patch.object(client, "invoke", side_effect=[{"run_args": self.profile["run_args"]}, invalid]) as invoke:
            result = client.configure(self.path, self.profile, changes=["concurrency=0"])
        self.assertEqual(result, invalid)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual([call.args[1] for call in invoke.call_args_list], ["configuration", "validate"])
        selected = self.directory / "new binding.json"
        with patch.object(client, "invoke", return_value=invalid):
            output = io.StringIO()
            with redirect_stdout(output):
                code = client.main(["--profile", str(selected), "bind", "--from", str(self.path)])
        self.assertEqual(code, 2)
        self.assertFalse(selected.exists())

    def test_configure_saves_next_start_only_after_validation(self):
        self.save_profile()
        with patch.object(client, "invoke", side_effect=[{"run_args": self.profile["run_args"]},
                                                        {"state": "VALIDATED"}]) as invoke:
            result = client.configure(self.path, self.profile, changes=["concurrency=3"])
        self.assertEqual(result["applies_on"], "next_start")
        saved = client.read_profile(self.path)
        self.assertEqual(saved["run_args"], self.profile["run_args"] + ["--concurrency", "3"])
        self.assertEqual([call.args[1] for call in invoke.call_args_list], ["configuration", "validate"])
        self.assertEqual(saved["root"], self.profile["root"])

    def test_bind_replace_is_explicit_validates_first_and_only_saves_connection(self):
        before = self.save_profile()
        replacement = dict(self.profile, root=str(self.directory / "reviewed different runtime"))
        source = self.directory / "verified connection.json"
        source.write_text(json.dumps(replacement), encoding="utf-8")
        with patch.object(client, "invoke") as invoke:
            code, result = self.call_main("bind", "--from", str(source))
        self.assertEqual(code, 2)
        self.assertEqual(result["state"], "ERROR")
        invoke.assert_not_called()
        self.assertEqual(self.path.read_bytes(), before)

        with patch.object(client, "invoke", return_value={"state": "VALIDATED"}) as invoke, \
                patch.object(client, "write_profile", wraps=client.write_profile) as write:
            code, result = self.call_main("bind", "--replace", "--from", str(source))
        self.assertEqual(code, 0)
        self.assertEqual(result["state"], "BOUND")
        invoke.assert_called_once_with(replacement, "validate")
        write.assert_called_once_with(self.path, replacement, expected=hashlib.sha256(before).hexdigest())
        self.assertEqual(client.read_profile(self.path), replacement)
        self.assertFalse(Path(replacement["root"]).exists())

    def test_bind_replace_preserves_profile_when_validation_fails_or_is_unknown(self):
        before = self.save_profile()
        source = self.directory / "verified connection.json"
        source.write_text(json.dumps(dict(self.profile, root=str(self.directory / "new runtime"))), encoding="utf-8")
        for result in ({"state": "ERROR", "error": "Rejected"},
                       {"state": "UNKNOWN", "error": "TimeoutExpired"}):
            with self.subTest(result=result), patch.object(client, "invoke", return_value=result) as invoke:
                code, observed = self.call_main("bind", "--replace", "--from", str(source))
            self.assertEqual(code, 2)
            self.assertEqual(observed, result)
            invoke.assert_called_once()
            self.assertEqual(self.path.read_bytes(), before)

    def test_bind_replace_refuses_a_profile_edited_during_validation(self):
        self.save_profile()
        source = self.directory / "verified connection.json"
        source.write_text(json.dumps(dict(self.profile, root=str(self.directory / "new runtime"))), encoding="utf-8")
        concurrent = json.dumps(dict(self.profile, root=str(self.directory / "another operator edit"))).encode()

        def validate(*args, **kwargs):
            self.path.write_bytes(concurrent)
            return {"state": "VALIDATED"}

        with patch.object(client, "invoke", side_effect=validate) as invoke:
            code, result = self.call_main("bind", "--replace", "--from", str(source))
        self.assertEqual(code, 2)
        self.assertEqual(result["state"], "ERROR")
        self.assertIn("profile changed", result["message"])
        self.assertEqual(self.path.read_bytes(), concurrent)
        invoke.assert_called_once()

    def test_initial_bind_creates_profile_but_replace_requires_an_existing_one(self):
        source = self.directory / "verified connection.json"
        source.write_text(json.dumps(self.profile), encoding="utf-8")
        with patch.object(client, "invoke") as invoke:
            code, result = self.call_main("bind", "--replace", "--from", str(source))
        self.assertEqual(code, 2)
        self.assertEqual(result["state"], "ERROR")
        invoke.assert_not_called()
        self.assertFalse(self.path.exists())
        with patch.object(client, "invoke", return_value={"state": "VALIDATED"}) as invoke:
            code, result = self.call_main("bind", "--from", str(source))
        self.assertEqual(code, 0)
        self.assertEqual(result["state"], "BOUND")
        self.assertEqual(client.read_profile(self.path), self.profile)
        invoke.assert_called_once_with(self.profile, "validate")

    def test_profile_edit_during_validation_is_not_overwritten(self):
        self.save_profile()
        concurrent = dict(self.profile, root=str(self.directory / "new explicit binding"))
        concurrent_bytes = json.dumps(concurrent).encode()

        def invoke(profile, action, **parameters):
            if action == "configuration":
                return {"run_args": self.profile["run_args"]}
            self.path.write_bytes(concurrent_bytes)
            return {"state": "VALIDATED"}

        with patch.object(client, "invoke", side_effect=invoke), self.assertRaises(ValueError):
            client.configure(self.path, self.profile, changes=["hours=0"])
        self.assertEqual(self.path.read_bytes(), concurrent_bytes)

    def test_service_uses_authoritative_argv_and_plan_cas_without_local_rewrite(self):
        profile = dict(self.profile, service={"unit": "example-scout.service", "plan": "/private/start.json"},
                       run_args=["stale local args"])
        before = self.save_profile(profile)
        actual = ["--kimi-python", "/private/python", "--research", "/private/research.json",
                  "--openai-backend-config", "/private/provider.json", "--hours=24", "--token-budget", "200000"]
        responses = [{"run_args": actual, "plan_sha256": "a" * 64}, {"state": "VALIDATED"},
                     {"state": "CONFIGURED", "applies_on": "next_start"}]
        with patch.object(client, "invoke", side_effect=responses) as invoke:
            result = client.configure(self.path, profile, changes=["hours=0"])
        self.assertEqual(result["state"], "CONFIGURED")
        self.assertEqual([call.args[1] for call in invoke.call_args_list], ["configuration", "validate", "configure"])
        configured = invoke.call_args_list[-1]
        self.assertEqual(configured.kwargs, {"expected_plan_sha256": "a" * 64})
        self.assertEqual(configured.args[0]["run_args"], actual[:6] + actual[7:] + ["--hours", "0"])
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(profile["run_args"], ["stale local args"])

    def test_service_cas_failure_is_returned_and_never_retried(self):
        profile = dict(self.profile, service={"unit": "example-scout.service", "plan": "/private/start.json"})
        before = self.save_profile(profile)
        failed = {"state": "ERROR", "error": "PlanChanged"}
        responses = [{"run_args": self.profile["run_args"], "plan_sha256": "b" * 64},
                     {"state": "VALIDATED"}, failed]
        with patch.object(client, "invoke", side_effect=responses) as invoke:
            self.assertEqual(client.configure(self.path, profile, changes=["hours=0"]), failed)
        self.assertEqual(invoke.call_count, 3)
        self.assertEqual(self.path.read_bytes(), before)

    def test_cli_read_commands_and_start_resume_forward_only_selected_action(self):
        self.save_profile()
        cases = [(("config",), "configuration", {}),
                 (("start", "--resume"), "start", {"resume": True}),
                 (("observations", "--limit", "2", "--since", "1.5"), "observations", {"limit": 2, "since": 1.5}),
                 (("leads", "--repository", "owner/project"), "leads", {"limit": 3, "repositories": ["owner/project"]}),
                 (("inspect", "saved-source"), "inspect", {"source_ids": ["saved-source"]}),
                 (("job", "saved-source"), "job", {"source_id": "saved-source"}),
                 (("knowledge", "buffer lifetime"), "knowledge", {"query": "buffer lifetime", "limit": 3})]
        for arguments, action, parameters in cases:
            with self.subTest(action=action), patch.object(client, "invoke", return_value={"state": "OBSERVED"}) as invoke:
                code, result = self.call_main(*arguments)
                self.assertEqual(code, 0)
                self.assertEqual(result["state"], "OBSERVED")
                invoke.assert_called_once_with(self.profile, action, **parameters)

    def test_cli_leads_forwards_explicit_owner_selection_filters(self):
        self.save_profile()
        with patch.object(client, "invoke", return_value={"leads": []}) as invoke:
            code, result = self.call_main(
                "leads", "--limit", "1", "--repository", "owner/project",
                "--source-id", "retained", "--source-id", "retained",
                "--exclude-source-id", "protected", "--exclude-source-id", "older",
                "--include-needs-context",
            )
        self.assertEqual((code, result), (0, {"leads": []}))
        invoke.assert_called_once_with(
            self.profile, "leads", limit=1, repositories=["owner/project"],
            source_ids=["retained", "retained"], exclude_source_ids=["protected", "older"],
            include_needs_context=True,
        )

    def test_cli_unicode_results_are_lossless_ascii_wire_under_legacy_encodings(self):
        self.save_profile()
        code = """
import importlib.util
import sys
spec = importlib.util.spec_from_file_location('encoding_client', sys.argv[1])
client = importlib.util.module_from_spec(spec)
spec.loader.exec_module(client)
assert sys.stdout.encoding.lower() == sys.argv[4]
message = '\\u4e2d\\u6587\\u7ebf\\u7d22\\u4fdd\\u7559\\u539f\\u6837'
def observed(*args, **kwargs):
    if sys.argv[3] == 'error':
        raise ValueError(message)
    return {'state': 'OBSERVED', 'title': message}
client.invoke = observed
raise SystemExit(client.main(['--profile', sys.argv[2], 'status']))
"""
        for encoding in ("gbk", "ascii"):
            for mode in ("success", "error"):
                with self.subTest(encoding=encoding, mode=mode):
                    environment = dict(os.environ, PYTHONIOENCODING=encoding)
                    environment.pop("PYTHONPATH", None)
                    result = subprocess.run(
                        [sys.executable, "-B", "-c", code, str(SCRIPT), str(self.path), mode, encoding],
                        cwd=self.directory, env=environment, capture_output=True, timeout=15,
                    )
                    self.assertEqual(result.returncode, 0 if mode == "success" else 2, result.stderr)
                    observed = json.loads(result.stdout.decode("ascii"))
                    self.assertEqual(observed["title" if mode == "success" else "message"], "中文线索保留原样")

    def test_profile_writer_refuses_unrequested_overwrite_or_stale_digest(self):
        before = self.save_profile()
        with self.assertRaises(ValueError):
            client.write_profile(self.path, self.profile)
        with self.assertRaises(ValueError):
            client.write_profile(self.path, self.profile, expected="0" * 64)
        self.assertEqual(self.path.read_bytes(), before)
        digest = hashlib.sha256(before).hexdigest()
        changed = dict(self.profile, run_args=self.profile["run_args"] + ["--concurrency", "1"])
        client.write_profile(self.path, changed, expected=digest)
        self.assertEqual(client.read_profile(self.path), changed)

    @unittest.skipUnless((LIBRARY / "kimi_scout.py").is_file(), "requires a reviewed Scout library; set SCOUT_TEST_LIBRARY")
    def test_real_dispatcher_and_bridge_validate_without_creating_runtime(self):
        profile = dict(self.profile, library=str(LIBRARY))
        before = self.save_profile(profile)
        environment = dict(os.environ)
        environment.pop("PYTHONPATH", None)
        dispatcher = SCRIPT.with_name("contributor.py")
        for action in ("validate", "config"):
            result = subprocess.run(
                [sys.executable, "-I", "-B", str(dispatcher), "scout", "--profile", str(self.path), action],
                cwd=self.directory, env=environment, text=True, encoding="utf-8", capture_output=True, timeout=20,
            )
            self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
            observed = json.loads(result.stdout)
            self.assertEqual(observed["state"], "VALIDATED")
            self.assertEqual(observed["run_args"], profile["run_args"])
            self.assertFalse(observed["applied_to_running_process"])
        invalid = subprocess.run(
            [sys.executable, "-I", "-B", str(dispatcher), "scout", "--profile", str(self.path),
             "configure", "--set", "concurrency=0"],
            cwd=self.directory, env=environment, text=True, encoding="utf-8", capture_output=True, timeout=20,
        )
        self.assertEqual(invalid.returncode, 2)
        self.assertFalse(client.successful(json.loads(invalid.stdout)))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse(Path(profile["root"]).exists())

    @unittest.skipUnless((LIBRARY / "kimi_scout.py").is_file(), "requires a reviewed Scout library; set SCOUT_TEST_LIBRARY")
    def test_ssh_stdin_program_executes_real_bridge_locally_without_a_connection(self):
        # Transport is intercepted. Only the emitted Python stdin program is run
        # locally, proving the actual bridge/request framing without SSH/network.
        profile = dict(self.profile, library=str(LIBRARY), transport="ssh", ssh={"host": "not-contacted"})
        with patch.object(client.subprocess, "run", return_value=self.response({"state": "CAPTURED"})) as run:
            client.invoke(profile, "configuration")
        payload = run.call_args.kwargs["input"]
        result = subprocess.run([sys.executable, "-I", "-B", "-"], input=payload,
                                cwd=self.directory, text=True, encoding="utf-8", capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        observed = json.loads(result.stdout)
        self.assertIs(observed["ok"], True)
        self.assertEqual(observed["result"]["run_args"], profile["run_args"])
        self.assertFalse(Path(profile["root"]).exists())


if __name__ == "__main__":
    unittest.main()
