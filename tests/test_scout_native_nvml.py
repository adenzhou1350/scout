"""Offline transport/protection controls; no real GPU/NVML is queried here."""
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"scripts"))
import kimi_scout_gpu_verify as verify
import scout_native_nvml as monitor

GPU = "GPU-affdb123-1234-5678-90ab-123456789abc"
OTHER = "GPU-00000000-0000-0000-0000-000000000000"


def sample():
    return {"uuid": GPU, "index": 0, "total_mib": 32768, "memory_mib": 1000,
            "free_mib": 31000, "utilization": 100, "processes": [[GPU, "17", "shared"]]}


def fake_api():
    class Missing(RuntimeError):
        pass
    class NoData(RuntimeError):
        pass
    return types.SimpleNamespace(
        nvmlMemory_v2=0x02000028, NVMLError_NotFound=Missing, NVMLError_NoData=NoData,
        nvmlInit=mock.Mock(), nvmlShutdown=mock.Mock(),
        nvmlDeviceGetHandleByUUID=mock.Mock(return_value="handle"),
        nvmlDeviceGetUUID=mock.Mock(return_value=GPU.encode()),
        nvmlDeviceGetIndex=mock.Mock(return_value=0),
        nvmlDeviceGetMemoryInfo=mock.Mock(return_value=types.SimpleNamespace(
            total=32768*1024**2, used=1000*1024**2, free=31000*1024**2)),
        nvmlDeviceGetUtilizationRates=mock.Mock(return_value=types.SimpleNamespace(gpu=100)),
        nvmlDeviceGetComputeRunningProcesses=mock.Mock(return_value=[types.SimpleNamespace(pid=17)]),
        nvmlSystemGetProcessName=mock.Mock(return_value=b"shared"))


class SchemaTests(unittest.TestCase):
    def test_missing_process_name_keeps_pid_but_device_no_data_still_fails(self):
        api = fake_api()
        api.nvmlSystemGetProcessName.side_effect = api.NVMLError_NoData
        rows = monitor.nvml_snapshot(api, (GPU,))
        self.assertEqual(rows[GPU]["processes"], [[GPU, "17", "<unavailable:NVMLError_NoData>"]])
        self.assertEqual(monitor.validate_samples(rows, (GPU,))[GPU]["free_mib"], 31000)
        for method in ("nvmlDeviceGetHandleByUUID", "nvmlDeviceGetUUID", "nvmlDeviceGetMemoryInfo",
                       "nvmlDeviceGetUtilizationRates", "nvmlDeviceGetComputeRunningProcesses",
                       "nvmlDeviceGetIndex"):
            api = fake_api()
            getattr(api, method).side_effect = api.NVMLError_NoData
            with self.subTest(method=method), self.assertRaises(api.NVMLError_NoData) as caught:
                monitor.nvml_snapshot(api, (GPU,))
            self.assertEqual(caught.exception.scout_nvml_call, method)

    def test_api_failures_identify_exact_field_without_fallback(self):
        for name in ("nvmlDeviceGetHandleByUUID", "nvmlDeviceGetUUID", "nvmlDeviceGetMemoryInfo",
                     "nvmlDeviceGetUtilizationRates", "nvmlDeviceGetComputeRunningProcesses",
                     "nvmlSystemGetProcessName", "nvmlDeviceGetIndex"):
            api = fake_api()
            getattr(api, name).side_effect = RuntimeError("synthetic API failure")
            with self.subTest(name=name), self.assertRaises(RuntimeError) as caught:
                monitor.nvml_snapshot(api, (GPU,))
            self.assertEqual(caught.exception.scout_nvml_call, name)

    def test_v2_view_and_selected_process_inventory(self):
        api = fake_api()
        rows = monitor.nvml_snapshot(api, (GPU,))
        self.assertEqual(monitor.validate_samples(rows, (GPU,)), {GPU: sample()})
        api.nvmlDeviceGetMemoryInfo.assert_called_once_with("handle", version=0x02000028)
        api.nvmlDeviceGetHandleByUUID.assert_called_once_with(GPU)
        api.nvmlSystemGetProcessName.side_effect = api.NVMLError_NotFound
        self.assertEqual(monitor.nvml_snapshot(api, (GPU,))[GPU]["processes"][0][2], "N/A")
        api.nvmlDeviceGetMemoryInfo.side_effect = RuntimeError("unsupported v2")
        with self.assertRaisesRegex(RuntimeError, "unsupported v2"):
            monitor.nvml_snapshot(api, (GPU,))

    def test_invalid_reply_never_becomes_a_sample(self):
        bad = [
            {}, {OTHER: sample()}, {GPU: {**sample(), "uuid": OTHER}},
            {GPU: {**sample(), "free_mib": 32769}},
            {GPU: {**sample(), "memory_mib": -1}},
            {GPU: {**sample(), "utilization": True}},
            {GPU: {**sample(), "extra": "unrecognized"}},
            {GPU: {**sample(), "processes": [[OTHER, "17", "foreign"]]}},
            {GPU: {**sample(), "processes": [[GPU, "0", "invalid"]]}},
            {GPU: {**sample(), "processes": [[GPU, 17, "not-string"]]}},
        ]
        for row in bad:
            with self.subTest(row=row), self.assertRaises(ValueError):
                monitor.validate_samples(row, (GPU,))
        with self.assertRaises(ValueError):
            monitor.validate_samples({GPU: sample(), OTHER: {**sample(), "uuid": OTHER}}, (GPU, OTHER))

    def test_bad_options_do_not_lock_or_launch(self):
        with (mock.patch.object(sys, "platform", "linux"),
              mock.patch.object(verify, "gpu_lock") as lock,
              mock.patch.object(subprocess, "Popen") as start):
            for options in ({"monitor_backend": "other"}, {"monitor_backend": "nvml"},
                            {"nvml_python": sys.executable},
                            {"monitor_backend": "nvml", "nvml_python": "relative/python"}):
                with self.subTest(options=options), self.assertRaises(ValueError):
                    verify.run_native(gpu_uuid=GPU, format="pytest-junit", **options)
            lock.assert_not_called()
            start.assert_not_called()

    def test_worker_initializes_only_on_request_and_never_retries_invalid_input(self):
        api = fake_api()
        for request, success in ((b"", False), (b'{"request":0}\n', True),
                                 (b'{"request":5}\n', False), (b'{"request":false}\n', False),
                                 (b'{"request":0.0}\n', False), (b'{"request":0}', False),
                                 (b'x'*129, False)):
            api.nvmlInit.reset_mock()
            stdin = types.SimpleNamespace(buffer=io.BytesIO(request))
            stdout = io.TextIOWrapper(io.BytesIO(), encoding="utf-8", write_through=True)
            with (mock.patch.object(sys, "stdin", stdin), mock.patch.object(sys, "stdout", stdout),
                  mock.patch.dict(sys.modules, {"pynvml": api}),
                  mock.patch.object(monitor, "parent_death_signal")):
                code = monitor.worker((GPU,), os.getpid())
                raw = stdout.buffer.getvalue()
            self.assertEqual(api.nvmlInit.call_count, int(success))
            if success:
                reply = json.loads(raw)
                self.assertEqual(reply["request"], 0)
                self.assertEqual(reply["samples"], {GPU: sample()})
            elif request:
                self.assertEqual(code, 1)
                self.assertIn(b'"error"', raw)


# Real POSIX pipes/process groups, but a synthetic worker instead of pynvml.
PREFIX = "import json,sys,time\nrow=" + repr(sample()) + "\n"
GOOD = ("for raw in sys.stdin:\n"
        " req=json.loads(raw)['request']\n"
        " print(json.dumps({'request':req,'samples':{"+repr(GPU)+":row},'observed':time.monotonic()}),flush=True)\n")


@unittest.skipUnless(sys.platform == "linux", "Linux private process/pipes controls")
class TransportTests(unittest.TestCase):
    def worker_only(self, code):
        original = subprocess.Popen
        def substituted(command, **options):
            if "--worker" in command:
                return original([sys.executable, "-I", "-B", "-c", PREFIX+code], **options)
            return original(command, **options)
        return mock.patch.object(subprocess, "Popen", side_effect=substituted)

    def launch(self, code):
        original = subprocess.Popen
        def substituted(command, **options):
            self.assertEqual(command[4:6], ["--worker", str(os.getpid())])
            self.assertEqual(command[6:], [GPU])
            self.assertTrue(options["start_new_session"])
            self.assertNotIn("PYTHONPATH", options["env"])
            self.assertEqual(options["env"]["CUDA_VISIBLE_DEVICES"], "")
            return original([sys.executable, "-I", "-B", "-c", PREFIX+code], **options)
        return mock.patch.object(subprocess, "Popen", side_effect=substituted)

    def test_fresh_frames_one_worker_and_reaped_lifetime(self):
        with self.launch(GOOD), monitor.NvmlMonitor(sys.executable, (GPU,)) as client:
            pid = client.process.pid
            for _ in range(3):
                self.assertEqual(client.snapshot(GPU), sample())
            self.assertEqual(client.evidence["completed_requests"], 3)
        self.assertTrue(client.evidence["cleanup_verified"])
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_invalid_error_eof_stale_and_oversized_frames_fail_closed(self):
        cases = (
            "for raw in sys.stdin:\n print('{}',flush=True)\n",
            "for raw in sys.stdin:\n print(json.dumps({'error':'driver-failed'}),flush=True)\n",
            "for raw in sys.stdin:\n print(json.dumps({'request':99,'samples':{"+repr(GPU)+":row},'observed':time.monotonic()}),flush=True)\n",
            "for raw in sys.stdin:\n print(json.dumps({'request':0,'samples':{"+repr(GPU)+":row},'observed':0}),flush=True)\n",
            "for raw in sys.stdin:\n print('x'*524289,flush=True)\n",
            "sys.stdin.readline()\n",
        )
        for code in cases:
            with self.subTest(code=code), self.launch(code):
                with monitor.NvmlMonitor(sys.executable, (GPU,)) as client:
                    with self.assertRaises((ValueError, RuntimeError)):
                        client.snapshot(GPU)
                    self.assertTrue(client.broken)
                    with self.assertRaises(ValueError):
                        client.snapshot(GPU)
                self.assertTrue(client.evidence["cleanup_verified"])

    def test_hung_worker_times_out_without_stale_fallback_then_is_killed(self):
        self.assertEqual(monitor.DEADLINE, 5)
        with self.launch("sys.stdin.readline()\ntime.sleep(30)\n"), mock.patch.object(monitor, "DEADLINE", 0.3):
            with monitor.NvmlMonitor(sys.executable, (GPU,)) as client:
                with self.assertRaises(subprocess.TimeoutExpired) as caught:
                    client.snapshot(GPU)
                self.assertEqual(caught.exception.scout_gpu_query, "nvml")
                self.assertEqual(client.evidence["completed_requests"], 0)
            self.assertTrue(client.evidence["cleanup_verified"])
            self.assertLess(client.process.returncode, 0)

    def test_parent_death_signal_kills_child_even_without_context_cleanup(self):
        # A private subreaper controller reaps its grandchild. No NVML is
        # initialized, and the test never changes the host's service settings.
        child = (
            "import os,pathlib,sys,time;sys.path.insert(0,sys.argv[1]);"
            "from scout_native_nvml import parent_death_signal;"
            "parent_death_signal(int(sys.argv[2]));"
            "pathlib.Path(sys.argv[3]).write_text(str(os.getpid()));time.sleep(30)")
        owner = (
            "import os,subprocess,sys,time;"
            "subprocess.Popen([sys.executable,'-I','-B','-c',"+repr(child)+
            ",sys.argv[1],str(os.getpid()),sys.argv[2]],stdin=subprocess.DEVNULL,"
            "stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL);time.sleep(30)")
        controller = (
            "import ctypes,os,pathlib,signal,subprocess,sys,time\n"
            "assert ctypes.CDLL(None).prctl(36,1,0,0,0)==0\n"  # PR_SET_CHILD_SUBREAPER
            "owner=subprocess.Popen([sys.executable,'-I','-B','-c',"+repr(owner)+",*sys.argv[1:]])\n"
            "worker=None;reaped=False\n"
            "try:\n"
            " ready=pathlib.Path(sys.argv[2]);deadline=time.monotonic()+5\n"
            " while not ready.exists() and time.monotonic()<deadline:time.sleep(0.01)\n"
            " worker=int(ready.read_text());owner.kill();owner.wait(timeout=2)\n"
            " deadline=time.monotonic()+3\n"
            " while time.monotonic()<deadline:\n"
            "  got,status=os.waitpid(worker,os.WNOHANG)\n"
            "  if got:reaped=True;break\n"
            "  time.sleep(0.01)\n"
            " assert reaped and os.WIFSIGNALED(status) and os.WTERMSIG(status)==signal.SIGKILL\n"
            "finally:\n"
            " if owner.poll() is None:owner.kill();owner.wait()\n"
            " if worker and not reaped:\n"
            "  try:os.kill(worker,signal.SIGKILL)\n"
            "  except ProcessLookupError:pass\n"
            "  os.waitpid(worker,0)\n")
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run([sys.executable, "-I", "-B", "-c", controller,
                str(Path(monitor.__file__).parent), str(Path(directory)/"ready")],
                capture_output=True, text=True, timeout=12)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_low_memory_monitor_terminates_real_owned_cpu_subject(self):
        # A real sleeping child proves this backend still reaches the original
        # guard/capture cleanup path. It performs no Torch/CUDA work.
        code = ("for raw in sys.stdin:\n"
                " req=json.loads(raw)['request']\n"
                " if req>=3: row['free_mib']=1\n"
                " print(json.dumps({'request':req,'samples':{"+repr(GPU)+":row},'observed':time.monotonic()}),flush=True)\n")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            subject = root/"subject.py"
            subject.write_text("import os,pathlib,time\npathlib.Path('subject-pid').write_text(str(os.getpid()))\ntime.sleep(30)\n")
            with self.worker_only(code):
                result = verify.run_native(
                    gpu_uuid=GPU, lock_dir=root/"locks", min_free_mib=6144,
                    max_admission_utilization=100, monitor_backend="nvml", nvml_python=sys.executable,
                    cwd=root, output=root/"capture", sources={"subject.py": hashlib.sha256(subject.read_bytes()).hexdigest()},
                    format="pytest-junit", expected_tests=["subject::not_executed"], timeout=10,
                    command=[sys.executable, "-I", str(subject)])
            self.assertEqual(result["status"], "INCONCLUSIVE")
            self.assertIn("lost required free-memory reserve", result["execution_guard"]["failure"]["reason"])
            self.assertTrue(result["gpu_monitor"]["cleanup_verified"])
            with self.assertRaises(ProcessLookupError):
                os.kill(int((root/"subject-pid").read_text()), 0)

    def test_unavailable_name_does_not_mask_subject_signal_or_create_a_pass(self):
        code = "row['processes'][0][2]='<unavailable:NVMLError_NoData>'\n"+GOOD
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            subject = root/"subject.py"
            subject.write_text("import os,resource,signal\nresource.setrlimit(resource.RLIMIT_CORE,(0,0))\nos.kill(os.getpid(),signal.SIGSEGV)\n")
            with self.worker_only(code):
                result = verify.run_native(
                    gpu_uuid=GPU, lock_dir=root/"locks", min_free_mib=6144,
                    max_admission_utilization=100, monitor_backend="nvml", nvml_python=sys.executable,
                    cwd=root, output=root/"capture", sources={"subject.py": hashlib.sha256(subject.read_bytes()).hexdigest()},
                    format="pytest-junit", expected_tests=["subject::not_executed"], timeout=10,
                    command=[sys.executable, "-I", str(subject)])
            self.assertEqual(result["exit_code"], -11)
            self.assertNotEqual(result["status"], "TESTS_PASSED")
            self.assertIsNone(result["execution_guard"]["failure"])
            self.assertEqual(result["execution_guard"]["postflight"]["processes"][0][2],
                             "<unavailable:NVMLError_NoData>")
            self.assertTrue(result["gpu_monitor"]["cleanup_verified"])


if __name__ == "__main__":
    unittest.main()
