"""Opt-in owner monitor: fresh NVML snapshots in one killable private worker.

No CUDA workload, network, recovery retry, stale-sample fallback or model tool.
The owner binds the explicit interpreter, pynvml and driver library separately.
Importing/exporting this module does not import pynvml or enumerate devices.
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re
import select
import signal
import subprocess
import sys
import time

UUID_RE = r"GPU-[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
DEADLINE = 5
MAX_REPLY = 512 * 1024


def checked_devices(devices):
    if (not isinstance(devices, (list, tuple)) or not 1 <= len(devices) <= 8
            or any(not isinstance(v, str) or not re.fullmatch(UUID_RE, v) for v in devices)
            or len({v.lower() for v in devices}) != len(devices)):
        raise ValueError("NVML monitor requires 1..8 distinct full GPU UUIDs")
    return tuple(devices)


def text(value):
    return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else str(value)


def nvml_call(nvml, name, *args, **kwargs):
    try:
        return getattr(nvml, name)(*args, **kwargs)
    except Exception as error:
        error.scout_nvml_call = name
        raise


def nvml_snapshot(nvml, devices):
    samples = {}
    for uuid in devices:
        handle = nvml_call(nvml, "nvmlDeviceGetHandleByUUID", uuid)
        actual = text(nvml_call(nvml, "nvmlDeviceGetUUID", handle))
        # V2 keeps reserved driver memory separate, like nvidia-smi memory.used.
        # Unsupported APIs fail closed; do not silently select a different view.
        memory = nvml_call(nvml, "nvmlDeviceGetMemoryInfo", handle, version=nvml.nvmlMemory_v2)
        utilization = nvml_call(nvml, "nvmlDeviceGetUtilizationRates", handle)
        processes = []
        for process in nvml_call(nvml, "nvmlDeviceGetComputeRunningProcesses", handle):
            try:
                name = text(nvml_call(nvml, "nvmlSystemGetProcessName", process.pid))
            except nvml.NVMLError_NotFound:
                name = "N/A"  # The enumerated process may have just exited.
            except nvml.NVMLError_NoData:
                # Observed for an enumerated PID that became a zombie. Keep the
                # PID and an explicit unavailable name, never invent telemetry.
                name = "<unavailable:NVMLError_NoData>"
            processes.append([actual, str(process.pid), name])
        samples[uuid] = {
            "uuid": actual, "index": nvml_call(nvml, "nvmlDeviceGetIndex", handle),
            "total_mib": memory.total // 1024**2, "memory_mib": memory.used // 1024**2,
            "free_mib": memory.free // 1024**2, "utilization": utilization.gpu,
            "processes": processes,
        }
    return samples


def validate_samples(samples, devices):
    keys = {"uuid", "index", "total_mib", "memory_mib", "free_mib", "utilization", "processes"}
    if not isinstance(samples, dict) or set(samples) != set(devices):
        raise ValueError("NVML reply does not cover the exact device set")
    indices = set()
    for uuid in devices:
        row = samples[uuid]
        if (not isinstance(row, dict) or set(row) != keys
                or not isinstance(row["uuid"], str) or row["uuid"].lower() != uuid.lower()
                or any(type(row[k]) is not int for k in ("index", "total_mib", "memory_mib", "free_mib", "utilization"))
                or row["index"] < 0 or row["index"] in indices or row["total_mib"] <= 0
                or not 0 <= row["memory_mib"] <= row["total_mib"]
                or not 0 <= row["free_mib"] <= row["total_mib"]
                or not 0 <= row["utilization"] <= 100 or not isinstance(row["processes"], list)):
            raise ValueError("Invalid NVML identity or counters")
        indices.add(row["index"])
        for process in row["processes"]:
            if (not isinstance(process, list) or len(process) != 3
                    or not all(isinstance(v, str) for v in process)
                    or process[0].lower() != uuid.lower() or not process[1].isdigit()
                    or int(process[1]) <= 0):
                raise ValueError("Invalid NVML compute process inventory")
    return samples


def nvml_nvlink_snapshot(nvml, devices):
    """Read UUID-bound P2P link states without importing CUDA or a model.

    The NVML scan bound is recorded, not a physical topology assertion. Query
    errors remain errors; they do not become absent links or healthy fabric.
    """
    limit = nvml.NVML_NVLINK_MAX_LINKS
    if type(limit) is not int or not 1 <= limit <= 64:
        raise ValueError("Unrecognized NVML link scan bound")
    samples = {}
    for uuid in devices:
        handle = nvml_call(nvml, "nvmlDeviceGetHandleByUUID", uuid)
        actual = text(nvml_call(nvml, "nvmlDeviceGetUUID", handle))
        device_index = nvml_call(nvml, "nvmlDeviceGetIndex", handle)
        if actual.lower() != uuid.lower() or type(device_index) is not int or device_index < 0:
            raise ValueError("NVML link handle does not match selected UUID")
        links = []
        for index in range(limit):
            p2p = nvml_call(nvml, "nvmlDeviceGetNvLinkCapability", handle, index,
                            nvml.NVML_NVLINK_CAP_P2P_SUPPORTED)
            if type(p2p) not in (int, bool) or p2p not in (0, 1):
                raise ValueError("Unrecognized NVML link counters")
            active = nvml_call(nvml, "nvmlDeviceGetNvLinkState", handle, index) if p2p else None
            if p2p and (type(active) not in (int, bool) or active not in (0, 1)):
                raise ValueError("Unrecognized NVML link counters")
            links.append({"link": index, "p2p": bool(p2p),
                          "active": bool(active) if p2p else None})
        samples[uuid] = {"uuid": actual, "index": device_index,
                         "scan_limit": limit, "links": links}
    return samples


def validate_nvlink_samples(samples, devices):
    if not isinstance(samples, dict) or set(samples) != set(devices):
        raise ValueError("NVML link reply does not cover the exact device set")
    indices = set()
    for uuid in devices:
        row = samples[uuid]
        if (not isinstance(row, dict) or set(row) != {"uuid", "index", "scan_limit", "links"}
                or not isinstance(row["uuid"], str) or row["uuid"].lower() != uuid.lower()
                or type(row["index"]) is not int or row["index"] < 0 or row["index"] in indices
                or type(row["scan_limit"]) is not int or not 1 <= row["scan_limit"] <= 64
                or not isinstance(row["links"], list) or len(row["links"]) != row["scan_limit"]):
            raise ValueError("Invalid NVML link identity or scan bound")
        indices.add(row["index"])
        for index, link in enumerate(row["links"]):
            if (not isinstance(link, dict) or set(link) != {"link", "p2p", "active"}
                    or type(link["link"]) is not int or link["link"] != index
                    or type(link["p2p"]) is not bool
                    or link["p2p"] and type(link["active"]) is not bool
                    or not link["p2p"] and link["active"] is not None):
                raise ValueError("Invalid NVML link state")
    return samples


def parent_death_signal(parent_pid):
    import ctypes

    if sys.platform != "linux" or type(parent_pid) is not int or parent_pid <= 0:
        raise ValueError("Monitor worker needs its Linux owner PID")
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(1, signal.SIGKILL, 0, 0, 0) != 0:  # PR_SET_PDEATHSIG
        raise OSError(ctypes.get_errno(), "Cannot bind monitor parent lifetime")
    if os.getppid() != parent_pid:  # Close the owner-death-before-prctl race.
        raise RuntimeError("Monitor owner already exited")


def worker(devices, parent_pid, *, query="headroom"):
    devices = checked_devices(devices)
    if query not in ("headroom", "nvlink"):
        raise ValueError("Unknown NVML query mode")
    nvml = None
    try:
        parent_death_signal(parent_pid)
        expected = 0
        while raw := sys.stdin.buffer.readline(129):
            if len(raw) > 128 or not raw.endswith(b"\n"):
                raise ValueError("Invalid monitor request")
            request = json.loads(raw)
            if (not isinstance(request, dict) or set(request) != {"request"}
                    or type(request["request"]) is not int or request["request"] != expected):
                raise ValueError("Invalid monitor request")
            if nvml is None:
                import pynvml
                nvml_call(pynvml, "nvmlInit")
                nvml = pynvml
            samples = (validate_samples(nvml_snapshot(nvml, devices), devices)
                       if query == "headroom" else
                       validate_nvlink_samples(nvml_nvlink_snapshot(nvml, devices), devices))
            reply = {"request": expected, "samples": samples, "observed": time.monotonic()}
            encoded = (json.dumps(reply, allow_nan=False) + "\n").encode()
            if len(encoded) > MAX_REPLY:
                raise ValueError("NVML reply exceeds bounded pipe budget")
            sys.stdout.buffer.write(encoded)
            sys.stdout.buffer.flush()
            expected += 1
    except Exception as error:
        print(json.dumps({"error": type(error).__name__,
                          "call": getattr(error, "scout_nvml_call", "worker")}), flush=True)
        return 1
    finally:
        if nvml is not None:
            nvml.nvmlShutdown()
    return 0


def group_exists(pid):
    try:
        os.killpg(pid, 0)
        return True
    except ProcessLookupError:
        return False


class NvmlMonitor:
    """Owner-only Linux context. Every snapshot must finish within five seconds."""

    def __init__(self, python, devices, *, query="headroom"):
        self.devices = checked_devices(devices)
        if query not in ("headroom", "nvlink"):
            raise ValueError("Unknown NVML query mode")
        self.query = query
        self.python = Path(python)
        if sys.platform != "linux" or not self.python.is_absolute() or not self.python.is_file():
            raise ValueError("NVML monitor requires an explicit existing Linux Python")
        self.process = None
        self.request = 0
        self.broken = False
        self.evidence = {"backend": "nvml-worker", "request_timeout_seconds": DEADLINE,
                         "completed_requests": 0, "cleanup_verified": False}

    def __enter__(self):
        if self.process is not None:
            raise ValueError("Do not reuse a monitor context")
        self.process = subprocess.Popen(
            [str(self.python), "-I", "-B", str(Path(__file__).resolve()),
             "--worker" if self.query == "headroom" else "--nvlink-worker", str(os.getpid()), *self.devices],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "CUDA_VISIBLE_DEVICES": "",
                 "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1"},
            start_new_session=True, close_fds=True, bufsize=0)
        self.evidence["worker_pid"] = self.process.pid
        return self

    def snapshot_group(self, devices):
        if tuple(devices) != self.devices or self.process is None or self.broken:
            raise ValueError("Monitor is not active for this exact device set")
        started = time.monotonic()
        try:
            if self.process.poll() is not None:
                raise RuntimeError("NVML worker exited")
            self.process.stdin.write((json.dumps({"request": self.request})+"\n").encode())
            body = bytearray()
            while not body.endswith(b"\n"):
                remaining = DEADLINE - (time.monotonic() - started)
                if remaining <= 0 or not select.select([self.process.stdout], [], [], remaining)[0]:
                    raise subprocess.TimeoutExpired("NVML snapshot", DEADLINE)
                block = os.read(self.process.stdout.fileno(), min(8192, MAX_REPLY+1-len(body)))
                if not block:
                    raise RuntimeError("NVML worker pipe closed")
                body.extend(block)
                if len(body) > MAX_REPLY or b"\n" in body[:-1]:
                    raise ValueError("Invalid or oversized NVML reply frame")
            reply = json.loads(body)
            now = time.monotonic()
            if (isinstance(reply, dict) and set(reply) in ({"error"}, {"error", "call"})
                    and all(isinstance(v, str) and re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]{0,99}", v) for v in reply.values())):
                self.evidence["worker_error"] = reply["error"]
                if "call" in reply:
                    self.evidence["worker_error_call"] = reply["call"]
                raise RuntimeError("NVML worker reported " + reply["error"])
            if (not isinstance(reply, dict) or set(reply) != {"request", "samples", "observed"}
                    or type(reply["request"]) is not int or reply["request"] != self.request
                    or type(reply["observed"]) not in (int, float) or not math.isfinite(reply["observed"])
                    or not started <= reply["observed"] <= now or now-started > DEADLINE):
                raise ValueError("Stale, mismatched or failed NVML reply")
            samples = (validate_samples(reply["samples"], self.devices)
                       if self.query == "headroom" else
                       validate_nvlink_samples(reply["samples"], self.devices))
            if time.monotonic()-started > DEADLINE:
                raise subprocess.TimeoutExpired("NVML snapshot", DEADLINE)
            self.request += 1
            self.evidence["completed_requests"] = self.request
            return samples
        except Exception as error:
            self.broken = True
            self.evidence["failure"] = type(error).__name__
            error.scout_gpu_query = "nvml"
            raise

    def snapshot(self, uuid):
        return self.snapshot_group((uuid,))[uuid]

    def require_nvlink(self):
        """Reject missing/inactive P2P links; a pass is not SDK readiness.

        Unsupported APIs and out-of-range link queries remain UNKNOWN, even if
        a particular SDK would ignore them. No automatic backend fallback follows.
        """
        if self.query != "nvlink":
            raise ValueError("NVLink preflight requires the explicit nvlink query mode")
        self.evidence["nvlink_preflight"] = {"state": "UNKNOWN"}
        samples = self.snapshot_group(self.devices)
        unavailable = []
        for uuid, sample in samples.items():
            p2p = [link for link in sample["links"] if link["p2p"]]
            if not p2p or not all(link["active"] for link in p2p):
                unavailable.append(uuid)
        self.evidence["nvlink_preflight"] = {
            "state": "UNAVAILABLE" if unavailable else "OBSERVED_P2P_LINKS_UP",
            "devices": samples,
            "boundary": "Passive UUID-bound NVML scan, not peer access, fabric, SDK or model readiness.",
        }
        if unavailable:
            raise RuntimeError("NVLink P2P links missing or inactive: " + ",".join(unavailable))
        return samples

    def __exit__(self, kind, error, traceback):
        process = self.process
        process.stdin.close()
        try:
            process.wait(timeout=0.25)
        except subprocess.TimeoutExpired:
            pass
        for sig in (signal.SIGTERM, signal.SIGKILL):
            if not group_exists(process.pid):
                break
            os.killpg(process.pid, sig)
            try:
                process.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                pass
        process.stdout.close()
        self.evidence["worker_exit_code"] = process.poll()
        self.evidence["cleanup_verified"] = process.poll() is not None and not group_exists(process.pid)
        if not self.evidence["cleanup_verified"]:
            raise RuntimeError("NVML monitor cleanup could not be verified")


def preflight_cli(argv):
    """Owner-only observation before costly preparation; accepts no workload."""
    import argparse

    parser = argparse.ArgumentParser(description=preflight_cli.__doc__)
    parser.add_argument("--python", type=Path, required=True)
    parser.add_argument("--gpu-uuid", action="append", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.output.exists() or args.output.is_symlink() or not args.output.parent.is_dir():
        raise ValueError("Preflight requires a fresh report in an existing directory")
    probe = NvmlMonitor(args.python, args.gpu_uuid, query="nvlink")
    started = time.monotonic()
    error = None
    try:
        with probe:
            probe.require_nvlink()
    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as caught:
        error = {"type": type(caught).__name__, "message": str(caught)}
    state = probe.evidence.get("nvlink_preflight", {}).get("state", "UNKNOWN")
    code = 0 if (error is None and state == "OBSERVED_P2P_LINKS_UP"
                 and probe.evidence["cleanup_verified"]) else 2
    report = {"state": state, "elapsed_seconds": time.monotonic() - started,
              "error": error, "monitor": probe.evidence,
              "scope": "Passive selected-UUID NVML scan, not peer access, fabric, SDK, model or execution authorization."}
    fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(report, stream, indent=2)
    print(json.dumps({"state": state, "output": str(args.output), "exit_code": code}))
    return code


if __name__ == "__main__":
    if len(sys.argv) >= 4 and sys.argv[1] in ("--worker", "--nvlink-worker"):
        raise SystemExit(worker(sys.argv[3:], int(sys.argv[2]),
                               query="nvlink" if sys.argv[1] == "--nvlink-worker" else "headroom"))
    if sys.argv[1:2] == ["--preflight"]:
        raise SystemExit(preflight_cli(sys.argv[2:]))
    raise SystemExit("Owner-only worker or explicit --preflight; no workload command is accepted")
