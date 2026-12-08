#!/usr/bin/env python3
"""Owner-invoked Linux GPU screen for explicitly reviewed, trusted Python code.

This is NOT a sandbox for arbitrary/unreviewed Kimi code. There is no Docker,
unshare, network isolation, or automatic delivery hook. The owner must review
all three files, including imports, resource use and absence of distributed work
for the three-file CLI. The optional native companion may use an explicitly
reviewed finite device set; it remains owner-only, not a model execution tool.
Run with the intended existing Torch/Triton interpreter. --reviewed-sha256 names
a JSON file containing exactly {"baseline": SHA256, "candidate": SHA256,
"test": SHA256}. Hashes bind the reviewed bytes, not their safety or correctness.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import inspect
import json
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path

MAX_FILE = 262_144
MAX_OUTPUT = 32_768
TIMEOUT = 30
MIN_HEADROOM_MIB = 6144
MAX_TORCH_ALLOC_MIB = 4096
MAX_UTILIZATION = 80
MARKER = "KIMI_GPU_VERIFY_RESULT="
SCOPE = "OWNER_REVIEWED_SINGLE_MODULE_GPU_SCREEN_NOT_UPSTREAM_SUITE"
UUID_RE = r"GPU-[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
HARNESS = f"""import json, sys, unittest
import torch
expected, inputs = sys.argv[1:]
if torch.cuda.device_count() != 1:
    raise RuntimeError("expected exactly one visible CUDA device")
actual = str(getattr(torch.cuda.get_device_properties(0), "uuid", ""))
if actual.lower().removeprefix("gpu-") != expected.lower().removeprefix("gpu-"):
    raise RuntimeError("visible CUDA UUID does not match selected UUID: " + actual)
torch.cuda.set_device(0)
total_mib = torch.cuda.get_device_properties(0).total_memory / (1024 * 1024)
torch.cuda.set_per_process_memory_fraction(min(0.25, {MAX_TORCH_ALLOC_MIB} / total_mib), 0)
torch.set_num_threads(1)
sys.path.insert(0, inputs)
suite = unittest.defaultTestLoader.discover(inputs, pattern="test_subject.py")
result = unittest.TextTestRunner(verbosity=2).run(suite)
torch.cuda.synchronize()
report = dict(uuid=actual, tests_run=result.testsRun, skipped=len(result.skipped),
              failures=len(result.failures), errors=len(result.errors))
print("KIMI_GPU_VERIFY_RESULT=" + json.dumps(report), flush=True)
sys.exit(0 if result.wasSuccessful() and result.testsRun >= 2 and not result.skipped else 1)
"""


def read_regular(value):
    path = Path(value).absolute()
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("inputs must be regular files")
    for entry in (path, *path.parents):
        info = entry.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ValueError("symlink/reparse input paths are not permitted")
    fd = os.open(
        path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    )
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("inputs must be regular files")
        data = stream.read(MAX_FILE + 1)
    if len(data) > MAX_FILE:
        raise ValueError("input exceeds 256 KiB")
    return data


def reviewed_inputs(paths, manifest):
    hashes = json.loads(read_regular(manifest))
    if not isinstance(hashes, dict) or set(hashes) != {"baseline", "candidate", "test"}:
        raise ValueError(
            "reviewed manifest requires exactly baseline, candidate, test hashes"
        )
    data = {}
    for name, path in paths.items():
        expected = hashes[name]
        if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected):
            raise ValueError("reviewed hashes must be lowercase SHA256 hex")
        if Path(path).suffix != ".py":
            raise ValueError("reviewed inputs must be .py files")
        data[name] = read_regular(path)
        if hashlib.sha256(data[name]).hexdigest() != expected:
            raise ValueError("reviewed SHA256 mismatch: " + name)
    return data, hashes


@contextmanager
def gpu_lock(directory, gpu_uuid):
    import fcntl

    directory = Path(directory).absolute()
    directory.mkdir(parents=True, exist_ok=True)
    if any(p.is_symlink() for p in (directory, *directory.parents)):
        raise ValueError("GPU lock path must not contain symlinks")
    gpu_uuid = "GPU-" + gpu_uuid[4:].lower()
    fd = os.open(
        directory / (gpu_uuid + ".lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600
    )
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("GPU lock must be a regular file")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)  # Keep the lock inode: unlinking would split cooperating owners.


def snapshot(gpu_uuid):
    return snapshot_group((gpu_uuid,))[gpu_uuid]


def snapshot_group(gpu_uuids):
    selected = {uuid.lower(): uuid for uuid in gpu_uuids}
    if not selected or len(selected) != len(gpu_uuids):
        raise ValueError("GPU inventory requires distinct selected UUIDs")

    def query(kind, fields):
        try:
            result = subprocess.run(
                [
                    "/usr/bin/nvidia-smi",
                    "--id=" + ",".join(gpu_uuids),
                    f"--query-{kind}={fields}",
                    "--format=csv,noheader,nounits",
                ],
                capture_output=True,
                text=True,
                timeout=5,
                check=True,
                env={"PATH": "/usr/bin:/bin", "LANG": "C"},
            )
        except (OSError, subprocess.SubprocessError) as error:
            error.scout_gpu_query = kind
            raise
        return list(csv.reader(result.stdout.strip().splitlines()))

    rows = query("gpu", "uuid,index,memory.total,memory.used,memory.free,utilization.gpu")
    samples = {}
    indices = set()
    for raw in rows:
        row = [item.strip() for item in raw]
        if len(row) != 6 or row[0].lower() not in selected:
            raise ValueError("nvidia-smi did not identify the exact selected GPUs")
        uuid = selected[row[0].lower()]
        if any(not value.isdigit() for value in row[1:]):
            raise ValueError("unrecognized nvidia-smi GPU metrics")
        index, total, used, free, utilization = map(int, row[1:])
        if uuid in samples or index in indices:
            raise ValueError("duplicate nvidia-smi GPU identity")
        indices.add(index)
        samples[uuid] = {
            "uuid": row[0], "index": index, "total_mib": total, "memory_mib": used,
            "free_mib": free, "utilization": utilization, "processes": [],
        }
    if len(samples) != len(selected):
        raise ValueError("nvidia-smi did not identify the exact selected GPUs")
    processes = query("compute-apps", "gpu_uuid,pid,process_name")
    if any(len(p) != 3 or not p[1].strip().isdigit() for p in processes):
        raise ValueError("unrecognized nvidia-smi process inventory")
    for process in processes:
        uuid = selected.get(process[0].strip().lower())
        if uuid is not None:
            samples[uuid]["processes"].append(process)
    return samples


def _checked_headroom(sample, gpu_uuid):
    total, used, free, utilization = (
        sample[key] for key in ("total_mib", "memory_mib", "free_mib", "utilization")
    )
    if (sample["uuid"].lower() != gpu_uuid.lower()
            or any(type(value) is not int for value in (total, used, free, utilization))
            or total <= 0 or not 0 <= used <= total or not 0 <= free <= total
            or not 0 <= utilization <= 100):
        raise ValueError("invalid GPU identity or counters")
    return free, utilization


def idle_samples(gpu_uuid):
    """Require headroom for a bounded correctness screen; sharing is allowed."""
    samples = []
    for index in range(3):
        if index:
            time.sleep(1)
        sample = snapshot(gpu_uuid)
        free, utilization = _checked_headroom(sample, gpu_uuid)
        samples.append(sample)
        if free < MIN_HEADROOM_MIB or utilization > MAX_UTILIZATION:
            raise RuntimeError(
                "selected GPU lacks bounded headroom: " + json.dumps(sample)
            )
    return samples


class NativeGpuGuard:
    """Sample shared-device headroom; not isolation or a hardware memory quota."""

    def __init__(self, gpu_uuid, min_free_mib=MIN_HEADROOM_MIB,
                 max_admission_utilization=MAX_UTILIZATION, *, _snapshot=None):
        if not isinstance(gpu_uuid, str) or not re.fullmatch(UUID_RE, gpu_uuid):
            raise ValueError("native GPU capture requires a full GPU UUID")
        if type(min_free_mib) is not int or min_free_mib < MIN_HEADROOM_MIB:
            raise ValueError("headroom must be an integer at least 6144 MiB")
        if (type(max_admission_utilization) is not int
                or not 0 <= max_admission_utilization <= 100):
            raise ValueError("admission utilization must be an integer from 0 to 100")
        self.uuid = gpu_uuid
        self.min_free_mib = min_free_mib
        self.max_admission_utilization = max_admission_utilization
        self.next_sample = 0.0
        self._snapshot = _snapshot
        self.evidence = {
            "preflight": [], "running_samples": 0, "latest_running": None,
            "postflight": None, "minimum_free_mib": None, "maximum_utilization": None,
            "required_free_mib": min_free_mib,
            "max_admission_utilization": max_admission_utilization, "failure": None,
            "boundary": "Sampled NVML queries, potentially incomplete in containers; sharing allowed. "
                        "No CUDA ordinal mapping, workload cap, isolation or hardware quota is established.",
        }

    def observe(self, phase, sample):
        free, utilization = _checked_headroom(sample, self.uuid)
        sample = dict(sample, observed_at=time.time(),
                      processes=[[row[0], row[1], row[2][:256]] for row in sample["processes"][:64]],
                      processes_truncated=len(sample["processes"]) > 64,
                      process_names_truncated=any(len(row[2]) > 256 for row in sample["processes"][:64]))
        if phase == "admission":
            self.evidence["preflight"].append(sample)
        elif phase == "running":
            self.evidence["running_samples"] += 1
            self.evidence["latest_running"] = sample
        else:
            self.evidence["postflight"] = sample
        previous = self.evidence["minimum_free_mib"]
        self.evidence["minimum_free_mib"] = free if previous is None else min(previous, free)
        previous = self.evidence["maximum_utilization"]
        self.evidence["maximum_utilization"] = utilization if previous is None else max(previous, utilization)
        reason = None
        if free < self.min_free_mib:
            reason = "selected GPU lost required free-memory reserve"
        elif phase == "admission" and utilization > self.max_admission_utilization:
            reason = "selected GPU is too busy for admission"
        if reason:
            self.evidence["failure"] = self.evidence["failure"] or {"phase": phase, "reason": reason}
        return reason

    def record_error(self, phase, error):
        failure = {"phase": phase, "error": type(error).__name__}
        kind = getattr(error, "scout_gpu_query", None)
        if kind in ("gpu", "compute-apps", "nvml"):
            failure["query"] = kind
        self.evidence["failure"] = self.evidence["failure"] or failure

    def __call__(self, phase):
        try:
            if phase not in {"admission", "running", "postflight"}:
                raise ValueError("unknown guard phase")
            if phase == "admission" and self.evidence["preflight"]:
                raise ValueError("admission must not be reused")
            if phase == "running" and time.monotonic() < self.next_sample:
                return None
            for index in range(3 if phase == "admission" else 1):
                if index:
                    time.sleep(1)
                reason = self.observe(phase, (self._snapshot or snapshot)(self.uuid))
                if reason:
                    return reason
            self.next_sample = time.monotonic() + 1
            return None
        except Exception as error:
            self.record_error(phase, error)
            raise


class NativeGpuGroupGuard:
    """Keep each selected device's bounded evidence and fail on any lost reserve."""

    def __init__(self, devices, min_free_mib,
                 max_admission_utilization=MAX_UTILIZATION, *, _snapshot_group=None):
        self.guards = [NativeGpuGuard(uuid, min_free_mib, max_admission_utilization)
                       for uuid in devices]
        self.devices = tuple(g.uuid for g in self.guards)
        self.next_sample = 0.0
        self._snapshot_group = _snapshot_group
        self.evidence = {"devices": {g.uuid: g.evidence for g in self.guards},
                         "boundary": "Per-device sampled checks, not atomic telemetry or isolation."}

    def __call__(self, phase):
        try:
            if phase not in {"admission", "running", "postflight"}:
                raise ValueError("unknown guard phase")
            if phase == "admission" and any(g.evidence["preflight"] for g in self.guards):
                raise ValueError("admission must not be reused")
            if phase == "running" and time.monotonic() < self.next_sample:
                return None
            for index in range(3 if phase == "admission" else 1):
                if index:
                    time.sleep(1)
                samples = (self._snapshot_group or snapshot_group)(self.devices)
                failures = [guard.observe(phase, samples[guard.uuid]) for guard in self.guards]
                reason = next((failure for failure in failures if failure), None)
                if reason:
                    return reason
            self.next_sample = time.monotonic() + 1
            return None
        except Exception as error:
            for guard in self.guards:
                guard.record_error(phase, error)
            raise


def run_native(*, gpu_uuid=None, gpu_uuids=None, lock_dir="/workspace/kernel-opt/direct-gpu-locks",
               min_free_mib=MIN_HEADROOM_MIB,
               max_admission_utilization=MAX_UTILIZATION,
               monitor_backend="nvidia-smi", nvml_python=None, **arguments):
    """Owner-only pytest capture with cooperating locks for every reviewed GPU.

    Like scout_native_run.run(), this creates output. Pass an absent child
    of an existing directory, rather than precreating the output directory.

    The caller must review imports/resources, isolate source/env/caches, verify
    the actual visible CUDA UUID and set any cooperative allocator cap in the
    reviewed child. No source safety, environment identity or quota is inferred.
    Unlike the three-file CLI screen, this does not inject a Torch harness.
    The owner may explicitly admit a busier shared GPU for bounded correctness;
    utilization is not a memory guarantee or a suitable performance baseline.
    Optional monitor_backend="nvml" uses one private, killable read-only worker
    under an explicitly reviewed nvml_python. Pin that environment and driver;
    missing/stale/error replies fail closed within five seconds, with no retry.
    It preserves the same guard and does not expose a model execution tool.
    """
    if sys.platform != "linux" or arguments.get("format") != "pytest-junit":
        raise ValueError("native GPU capture requires Linux and pytest-junit")
    if any(key in arguments for key in ("_gpu_uuid", "_execution_guard")):
        raise ValueError("the companion owns UUID selection and the execution guard")
    if (monitor_backend not in ("nvidia-smi", "nvml")
            or (monitor_backend == "nvml") != (nvml_python is not None)):
        raise ValueError("NVML monitoring requires explicit backend and reviewed Python")
    if gpu_uuids is None:
        devices = [gpu_uuid]
    elif gpu_uuid is not None or not isinstance(gpu_uuids, (list, tuple)):
        raise ValueError("use one UUID or an explicit ordered device list")
    else:
        devices = list(gpu_uuids)
    if (not 1 <= len(devices) <= 8
            or any(not isinstance(uuid, str) or not re.fullmatch(UUID_RE, uuid) for uuid in devices)
            or len({uuid.lower() for uuid in devices}) != len(devices)):
        raise ValueError("native capture requires 1..8 distinct full GPU UUIDs")
    import scout_native_run

    try:
        inspect.signature(scout_native_run.run).bind_partial(
            _gpu_uuid=",".join(devices), _execution_guard=None
        )
    except (TypeError, ValueError) as error:
        raise ValueError(
            "native GPU companion requires a matching scout_native_run runtime "
            "accepting _gpu_uuid and _execution_guard; export and deploy both together"
        ) from error

    monitor = None
    if monitor_backend == "nvml":
        from scout_native_nvml import NvmlMonitor
        monitor = NvmlMonitor(nvml_python, devices)
    guard = (NativeGpuGuard(devices[0], min_free_mib, max_admission_utilization,
                            _snapshot=monitor.snapshot if monitor else None)
             if len(devices) == 1 else
             NativeGpuGroupGuard(devices, min_free_mib, max_admission_utilization,
                                 _snapshot_group=monitor.snapshot_group if monitor else None))
    with ExitStack() as locks:
        # One global order avoids opposing multi-device acquisitions. Keep the
        # caller's order separately for CUDA ordinal mapping.
        for uuid in sorted(devices, key=str.lower):
            locks.enter_context(gpu_lock(lock_dir, uuid))
        if monitor is not None:
            locks.enter_context(monitor)
        result = scout_native_run.run(**arguments, _gpu_uuid=",".join(devices),
                                      _execution_guard=guard)
    if monitor is not None:
        result["gpu_monitor"] = dict(monitor.evidence)
    return result


def group_exists(pgid):
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False


def clean_group(process):
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            break
        try:
            process.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            pass
        time.sleep(0.1)
        if not group_exists(process.pid):
            break
    process.wait(timeout=1)
    return not group_exists(process.pid)


def run_process(command, cwd, environment):
    identity = (
        {"user": 65534, "group": 65534, "extra_groups": []} if os.geteuid() == 0 else {}
    )
    process = subprocess.Popen(
        command,
        cwd=cwd,
        env=environment,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
        **identity,
    )
    captured = {"stdout": bytearray(), "stderr": bytearray()}
    truncated = {"stdout": False, "stderr": False}

    def drain(name, stream):
        while chunk := stream.read(4096):
            remaining = MAX_OUTPUT - len(captured[name])
            captured[name].extend(chunk[:remaining])
            truncated[name] |= len(chunk) > remaining
        stream.close()

    threads = [
        threading.Thread(target=drain, args=(name, getattr(process, name)), daemon=True)
        for name in captured
    ]
    for thread in threads:
        thread.start()
    timed_out = False
    try:
        process.wait(timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        timed_out = True
    finally:
        try:
            cleaned = clean_group(process)
        except (OSError, subprocess.TimeoutExpired):
            cleaned = False
        for thread in threads:
            thread.join(timeout=1)
    result = {
        "exit_code": process.returncode,
        "timed_out": timed_out,
        "cleanup": cleaned and not any(t.is_alive() for t in threads),
        "truncated": truncated,
    }
    result.update(
        {
            name: bytes(value).decode("utf-8", errors="replace")
            for name, value in captured.items()
        }
    )
    reports = [
        line[len(MARKER) :]
        for line in result["stdout"].splitlines()
        if line.startswith(MARKER)
    ]
    try:
        record = json.loads(reports[0]) if len(reports) == 1 else None
        valid = isinstance(record, dict) and isinstance(record.get("uuid"), str)
        valid = valid and all(
            type(record.get(k)) is int and record[k] >= 0
            for k in ("tests_run", "skipped", "failures", "errors")
        )
        result["tests"] = record if valid else None
    except (ValueError, TypeError):
        result["tests"] = None
    return result


def run_arm(data, test, gpu_uuid):
    with tempfile.TemporaryDirectory(prefix="kimi-reviewed-gpu-") as temporary:
        root = Path(temporary)
        root.chmod(0o711)
        inputs, scratch = root / "input", root / "scratch"
        inputs.mkdir()
        scratch.mkdir(mode=0o700)
        for name, content in {
            "subject.py": data,
            "test_subject.py": test,
            "harness.py": HARNESS.encode(),
        }.items():
            destination = inputs / name
            destination.write_bytes(content)
            destination.chmod(0o444)
        inputs.chmod(0o555)
        if os.geteuid() == 0:
            os.chown(scratch, 65534, 65534)
        environment = {
            "PATH": str(Path(sys.executable).parent) + ":/usr/bin:/bin",
            "LANG": "C.UTF-8",
            "HOME": str(scratch),
            "TMPDIR": str(scratch),
            "XDG_CACHE_HOME": str(scratch / "cache"),
            "TRITON_CACHE_DIR": str(scratch / "triton"),
            "TORCH_HOME": str(scratch / "torch"),
            "CUDA_CACHE_PATH": str(scratch / "cuda"),
            "CUDA_VISIBLE_DEVICES": gpu_uuid,
            "CUDA_DEVICE_ORDER": "PCI_BUS_ID",
            "OMP_NUM_THREADS": "1",
            "MKL_NUM_THREADS": "1",
        }
        try:
            return run_process(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    str(inputs / "harness.py"),
                    gpu_uuid,
                    str(inputs),
                ],
                scratch,
                environment,
            )
        finally:
            inputs.chmod(
                0o755
            )  # Permit the owning non-root controller to remove its input copies.


def verify(args):
    if sys.platform != "linux":
        raise ValueError("explicit owner-invoked Linux tool only")
    if not re.fullmatch(UUID_RE, args.gpu_uuid):
        raise ValueError("a full GPU UUID is required")
    data, hashes = reviewed_inputs(
        {name: getattr(args, name) for name in ("baseline", "candidate", "test")},
        args.reviewed_sha256,
    )
    report = {
        "scope": SCOPE,
        "qualified": False,
        "reviewed_sha256": hashes,
        "gpu_uuid": args.gpu_uuid,
        "arms": {},
    }
    with gpu_lock(args.lock_dir, args.gpu_uuid):
        report["initial_idle"] = idle_samples(args.gpu_uuid)
        for name in ("baseline", "candidate"):
            arm = report["arms"][name] = run_arm(
                data[name], data["test"], args.gpu_uuid
            )
            try:
                arm["after_idle"] = idle_samples(args.gpu_uuid)
            except Exception as exc:  # noqa: BLE001 - Any failed inventory must stop further GPU work.
                report["stopped"] = "post-run GPU inventory uncertain: " + str(exc)
                break
            tests = arm["tests"]
            valid_tests = (
                tests is not None
                and tests["tests_run"] >= 2
                and tests["skipped"] == 0
                and tests["uuid"].lower().removeprefix("gpu-")
                == args.gpu_uuid[4:].lower()
            )
            if (
                arm["timed_out"]
                or not arm["cleanup"]
                or any(arm["truncated"].values())
                or not valid_tests
                or arm["exit_code"] not in (0, 1)
            ):
                report["stopped"] = (
                    name
                    + " execution/cleanup evidence uncertain; no further arm launched"
                )
                break
    arms = report["arms"]
    report["matched_test_count"] = (
        len(arms) == 2
        and all(a["tests"] for a in arms.values())
        and arms["baseline"]["tests"]["tests_run"]
        == arms["candidate"]["tests"]["tests_run"]
        >= 2
        and all(a["tests"]["skipped"] == 0 for a in arms.values())
    )
    report["screen_passed"] = bool(
        report["matched_test_count"]
        and "stopped" not in report
        and arms["baseline"]["exit_code"] == 1
        and arms["baseline"]["tests"]["failures"] >= 1
        and arms["baseline"]["tests"]["errors"] == 0
        and arms["candidate"]["exit_code"] == 0
        and arms["candidate"]["tests"]["failures"] == 0
        and arms["candidate"]["tests"]["errors"] == 0
    )
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("baseline", "candidate", "test", "gpu-uuid", "reviewed-sha256"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--lock-dir", default="/workspace/kernel-opt/direct-gpu-locks")
    try:
        report = verify(parser.parse_args())
        print(json.dumps(report, ensure_ascii=False))
        return 0 if report["screen_passed"] else 2
    except Exception as exc:  # noqa: BLE001 - CLI boundary reports failure without qualification.
        print(json.dumps({"scope": SCOPE, "qualified": False, "error": str(exc)}))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
