"""UUID-bound passive NVLink preflight; no CUDA or real NVML in these tests."""
import io
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from copy import deepcopy
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import scout_native_nvml as monitor

GPU = "GPU-affdb123-1234-5678-90ab-123456789abc"
OTHER = "GPU-00000000-0000-0000-0000-000000000000"


def api():
    return types.SimpleNamespace(
        NVML_NVLINK_MAX_LINKS=2, NVML_NVLINK_CAP_P2P_SUPPORTED=7,
        nvmlInit=mock.Mock(), nvmlShutdown=mock.Mock(),
        nvmlDeviceGetHandleByUUID=mock.Mock(return_value="handle"),
        nvmlDeviceGetUUID=mock.Mock(return_value=GPU),
        nvmlDeviceGetIndex=mock.Mock(return_value=6),
        nvmlDeviceGetNvLinkCapability=mock.Mock(return_value=1),
        nvmlDeviceGetNvLinkState=mock.Mock(return_value=0),
    )


def row():
    return {"uuid": GPU, "index": 6, "scan_limit": 2,
            "links": [{"link": 0, "p2p": True, "active": False},
                      {"link": 1, "p2p": True, "active": False}]}


class LinkSchemaTests(unittest.TestCase):
    def test_inactive_links_are_bound_to_uuid_not_cuda_ordinal(self):
        nvml = api()
        samples = monitor.nvml_nvlink_snapshot(nvml, (GPU,))
        self.assertEqual(monitor.validate_nvlink_samples(samples, (GPU,)), {GPU: row()})
        nvml.nvmlDeviceGetHandleByUUID.assert_called_once_with(GPU)
        self.assertEqual(nvml.nvmlDeviceGetNvLinkState.call_args_list,
                         [mock.call("handle", 0), mock.call("handle", 1)])

    def test_non_p2p_links_do_not_invent_an_active_state(self):
        nvml = api()
        nvml.nvmlDeviceGetNvLinkCapability.side_effect = [1, 0]
        nvml.nvmlDeviceGetNvLinkState.return_value = 1
        got = monitor.nvml_nvlink_snapshot(nvml, (GPU,))[GPU]
        self.assertEqual(got["links"], [{"link": 0, "p2p": True, "active": True},
                                        {"link": 1, "p2p": False, "active": None}])
        nvml.nvmlDeviceGetNvLinkState.assert_called_once_with("handle", 0)

    def test_handle_mismatch_does_not_query_another_devices_links(self):
        nvml = api()
        nvml.nvmlDeviceGetUUID.return_value = OTHER
        with self.assertRaises(ValueError):
            monitor.nvml_nvlink_snapshot(nvml, (GPU,))
        nvml.nvmlDeviceGetNvLinkCapability.assert_not_called()

    def test_api_errors_and_unrecognized_counters_do_not_become_healthy(self):
        for name in ("nvmlDeviceGetNvLinkCapability", "nvmlDeviceGetNvLinkState"):
            nvml = api()
            getattr(nvml, name).side_effect = RuntimeError("unknown or unsupported API")
            with self.subTest(name=name), self.assertRaises(RuntimeError) as caught:
                monitor.nvml_nvlink_snapshot(nvml, (GPU,))
            self.assertEqual(caught.exception.scout_nvml_call, name)
        for value in ("1", 2, None, 1.0):
            nvml = api()
            nvml.nvmlDeviceGetNvLinkCapability.return_value = value
            with self.subTest(value=value), self.assertRaises(ValueError):
                monitor.nvml_nvlink_snapshot(nvml, (GPU,))
            nvml.nvmlDeviceGetNvLinkState.assert_not_called()

    def test_missing_or_corrupt_link_observations_are_rejected(self):
        changes = [{"uuid": OTHER}, {"index": True}, {"scan_limit": 0},
                   {"scan_limit": 65}, {"links": []}]
        for changed in changes:
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                monitor.validate_nvlink_samples({GPU: row() | changed}, (GPU,))
        for changed in [{"link": 1}, {"link": True}, {"p2p": 1},
                        {"active": 1}, {"active": None}, {"extra": "ignored"}]:
            value = row()
            value["links"][0].update(changed)
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                monitor.validate_nvlink_samples({GPU: value}, (GPU,))

    def test_link_worker_remains_lazy_and_uses_unchanged_request_frame(self):
        nvml = api()
        for request in (b"", b'{"request":0}\n'):
            nvml.nvmlInit.reset_mock()
            output = io.TextIOWrapper(io.BytesIO(), encoding="utf-8", write_through=True)
            with (mock.patch.object(sys, "stdin", types.SimpleNamespace(buffer=io.BytesIO(request))),
                  mock.patch.object(sys, "stdout", output),
                  mock.patch.dict(sys.modules, {"pynvml": nvml}),
                  mock.patch.object(monitor, "parent_death_signal")):
                self.assertEqual(monitor.worker((GPU,), os.getpid(), query="nvlink"), 0)
                raw = output.buffer.getvalue()
            self.assertEqual(nvml.nvmlInit.call_count, int(bool(request)))
            if request:
                reply = json.loads(raw)
                self.assertEqual(reply["request"], 0)
                self.assertEqual(reply["samples"], {GPU: row()})


class LinkCliTests(unittest.TestCase):
    def run_preflight(self, directory, state, error=None, cleanup=True):
        output = Path(directory) / "report.json"
        probe = mock.MagicMock()
        probe.__enter__.return_value = probe
        probe.__exit__.return_value = False
        probe.evidence = {"nvlink_preflight": {"state": state}, "cleanup_verified": cleanup}
        probe.require_nvlink.side_effect = error
        with (mock.patch.object(monitor, "NvmlMonitor", return_value=probe),
              mock.patch.object(sys, "stdout", io.StringIO())):
            code = monitor.preflight_cli(["--python", sys.executable, "--gpu-uuid", GPU,
                                          "--output", str(output)])
        return code, json.loads(output.read_text(encoding="utf-8"))

    def test_negative_and_unknown_observations_have_nonzero_cli_status(self):
        for state in ("UNAVAILABLE", "UNKNOWN"):
            with self.subTest(state=state), tempfile.TemporaryDirectory() as directory:
                code, report = self.run_preflight(directory, state, RuntimeError("not eligible"))
                self.assertEqual(code, 2)
                self.assertEqual(report["state"], state)
                self.assertEqual(report["error"]["type"], "RuntimeError")

    def test_positive_observation_requires_worker_cleanup(self):
        for cleanup in (False, True):
            with self.subTest(cleanup=cleanup), tempfile.TemporaryDirectory() as directory:
                code, report = self.run_preflight(directory, "OBSERVED_P2P_LINKS_UP", cleanup=cleanup)
                self.assertEqual(code, 0 if cleanup else 2)
                self.assertIn("not peer access, fabric, SDK, model", report["scope"])

    def test_existing_report_refuses_before_querying_and_preserves_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "report.json"
            output.write_bytes(b"retained")
            with mock.patch.object(monitor, "NvmlMonitor") as start:
                with self.assertRaises(ValueError):
                    monitor.preflight_cli(["--python", sys.executable, "--gpu-uuid", GPU,
                                           "--output", str(output)])
                start.assert_not_called()
            self.assertEqual(output.read_bytes(), b"retained")

    def test_error_after_positive_observation_is_not_success(self):
        with tempfile.TemporaryDirectory() as directory:
            code, report = self.run_preflight(
                directory, "OBSERVED_P2P_LINKS_UP", RuntimeError("query failed"))
            self.assertEqual(code, 2)
            self.assertEqual(report["error"]["message"], "query failed")


@unittest.skipUnless(sys.platform == "linux", "Linux worker pipes and process cleanup")
class LinkTransportTests(unittest.TestCase):
    def launch(self, response):
        original = subprocess.Popen
        program = ("import json,sys,time\nrow=" + repr(response) + "\n"
                   "for raw in sys.stdin:\n"
                   " request=json.loads(raw)['request']\n"
                   " print(json.dumps({'request':request,'samples':{" + repr(GPU)
                   + ":row},'observed':time.monotonic()}),flush=True)\n")
        def substituted(command, **options):
            self.assertEqual(command[4:6], ["--nvlink-worker", str(os.getpid())])
            self.assertEqual(command[6:], [GPU])
            self.assertEqual(options["env"]["CUDA_VISIBLE_DEVICES"], "")
            self.assertTrue(options["start_new_session"])
            return original([sys.executable, "-I", "-B", "-c", program], **options)
        return mock.patch.object(subprocess, "Popen", side_effect=substituted)

    def test_inactive_or_absent_p2p_links_raise_with_valid_negative_evidence(self):
        for response in (row(), row() | {"links": [
                {"link": i, "p2p": False, "active": None} for i in range(2)]}):
            with self.subTest(response=response), self.launch(response):
                with monitor.NvmlMonitor(sys.executable, (GPU,), query="nvlink") as client:
                    with self.assertRaisesRegex(RuntimeError, "missing or inactive"):
                        client.require_nvlink()
                    self.assertEqual(client.evidence["nvlink_preflight"]["state"], "UNAVAILABLE")
                    self.assertFalse(client.broken)  # Valid negative observation.
                self.assertTrue(client.evidence["cleanup_verified"])

    def test_observed_up_links_are_not_labelled_sdk_or_model_ready(self):
        response = deepcopy(row())
        for link in response["links"]:
            link["active"] = True
        with self.launch(response):
            with monitor.NvmlMonitor(sys.executable, (GPU,), query="nvlink") as client:
                self.assertEqual(client.require_nvlink(), {GPU: response})
                self.assertEqual(client.evidence["nvlink_preflight"]["state"], "OBSERVED_P2P_LINKS_UP")
                self.assertIn("not peer access, fabric, SDK or model readiness",
                              client.evidence["nvlink_preflight"]["boundary"])
            self.assertTrue(client.evidence["cleanup_verified"])

    def test_missing_state_reply_stays_unknown_and_is_not_reused(self):
        response = row()
        del response["links"][0]["active"]
        with self.launch(response):
            with monitor.NvmlMonitor(sys.executable, (GPU,), query="nvlink") as client:
                with self.assertRaises(ValueError):
                    client.require_nvlink()
                self.assertEqual(client.evidence["nvlink_preflight"]["state"], "UNKNOWN")
                self.assertTrue(client.broken)
                with self.assertRaises(ValueError):
                    client.require_nvlink()
            self.assertTrue(client.evidence["cleanup_verified"])


if __name__ == "__main__":
    unittest.main()
