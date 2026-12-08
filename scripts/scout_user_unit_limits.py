"""Construct an owner-reviewed CPU unit and inspect this process's limits.

No process launch, service control, provisioning, model tool or sandbox is
provided. The owner supplies execution authority, admission and result capture.
"""

from __future__ import annotations

import errno
import os
import re
import socket
from pathlib import Path


def _unit(unit):
    if (
        not isinstance(unit, str)
        or re.fullmatch(r"[a-z0-9][a-z0-9-]{0,95}", unit) is None
    ):
        raise ValueError("use one literal caller-owned unit basename")
    return unit


def _positive(name, value):
    if type(value) is not int or value < 1:
        raise ValueError(f"{name} must be a positive integer")
    return value


def unit_argv(
    unit, command, *, memory_mib, cpu_percent, tasks, wall_seconds, unix_only=False
):
    """Build argv; optional Unix-only sockets still require the worker probe.

    Limits/policy are owner choices, not authorization or target admission.
    """
    unit = _unit(unit)
    if type(unix_only) is not bool:
        raise ValueError("unix_only must be a boolean")
    for name, value in (
        ("memory_mib", memory_mib),
        ("cpu_percent", cpu_percent),
        ("tasks", tasks),
        ("wall_seconds", wall_seconds),
    ):
        _positive(name, value)
    if (
        not isinstance(command, (list, tuple))
        or not command
        or not command[0]
        or any(not isinstance(arg, str) or "\0" in arg for arg in command)
    ):
        raise ValueError("command needs a nonempty executable and literal argv strings")
    argv = [
        "/usr/bin/systemd-run",
        "--user",
        "--wait",
        "--pipe",
        "--collect",
        "--quiet",
        "--unit=" + unit,
        "-p",
        f"MemoryMax={memory_mib}M",
        "-p",
        "MemorySwapMax=0",
        "-p",
        f"TasksMax={tasks}",
        "-p",
        f"CPUQuota={cpu_percent}%",
        "-p",
        f"RuntimeMaxSec={wall_seconds}s",
        "-p",
        "TimeoutStopSec=1s",
        "-p",
        "KillMode=control-group",
        "-p",
        "NoNewPrivileges=yes",
    ]
    if unix_only:
        argv += ["-p", "RestrictAddressFamilies=AF_UNIX"]
    return [*argv, "--", *command]


def _read(path):
    return Path(path).read_text(encoding="utf-8")


def _verify_unix_only():
    """Probe new IP-socket denial without connecting to any service.

    This does not inspect inherited descriptors or isolate the host filesystem.
    Exhausted descriptors and other unrelated failures are not successful denial.
    """
    unix_family = getattr(socket, "AF_UNIX", None)
    if unix_family is None:
        raise ValueError("Unix sockets are unavailable; target must not run")
    denied = {}
    for name, family in (("ipv4", socket.AF_INET), ("ipv6", socket.AF_INET6)):
        try:
            with socket.socket(family, socket.SOCK_STREAM):
                pass
        except OSError as exc:
            if exc.errno not in (errno.EAFNOSUPPORT, errno.EPERM, errno.EACCES):
                raise ValueError(
                    "IP socket probe failed for an unrelated reason"
                ) from exc
            denied[name] = exc.errno
        else:
            raise ValueError(
                f"new {name} sockets remain available; target must not run"
            )
    left, right = socket.socketpair(unix_family, socket.SOCK_STREAM)
    with left, right:
        left.settimeout(0.5)
        right.settimeout(0.5)
        left.sendall(b"scout-unit-canary")
        if right.recv(64) != b"scout-unit-canary":
            raise ValueError("private Unix socketpair probe failed")
    return {"new_ip_socket_denial_errno": denied, "private_unix_socketpair": True}


def verify_current_limits(unit, *, memory_mib, cpu_percent, tasks, unix_only=False):
    """Check the calling process's visible cgroup-v2 leaf and NoNewPrivs.

    Requires the ordinary /sys/fs/cgroup view with a direct absolute membership
    path. Other mount namespaces abstain instead of guessing another group.
    These are sampled CPU/memory/task caps, not available headroom, filesystem
    isolation, runtime-deadline attestation, or future cleanup proof. unix_only
    additionally probes new IPv4/IPv6 stream-socket denial and private Unix IPC;
    it does not attest a network namespace or inherited socket isolation.
    """
    unit = _unit(unit)
    if type(unix_only) is not bool:
        raise ValueError("unix_only must be a boolean")
    for name, value in (
        ("memory_mib", memory_mib),
        ("cpu_percent", cpu_percent),
        ("tasks", tasks),
    ):
        _positive(name, value)
    membership = _read("/proc/self/cgroup")
    paths = [line[3:] for line in membership.splitlines() if line.startswith("0::")]
    if len(paths) != 1:
        raise ValueError("requires one visible cgroup-v2 membership")
    group = paths[0]
    parts = group.split("/")[1:]
    if (
        not group.startswith("/")
        or not parts
        or any(part in ("", ".", "..") for part in parts)
        or parts[-1] != unit + ".service"
    ):
        raise ValueError("this process is not in the exact requested unit")
    root = "/sys/fs/cgroup" + group
    facts = {
        name: _read(root + "/" + name).strip()
        for name in ("memory.max", "memory.swap.max", "pids.max", "cpu.max")
    }
    expected = {
        "memory.max": str(memory_mib * 1024**2),
        "memory.swap.max": "0",
        "pids.max": str(tasks),
    }
    if any(facts[key] != value for key, value in expected.items()):
        raise ValueError("kernel memory/swap/task limits differ from the owner request")
    cpu = facts["cpu.max"].split()
    if (
        len(cpu) != 2
        or any(re.fullmatch(r"[0-9]+", value) is None for value in cpu)
        or int(cpu[1]) < 1
        or int(cpu[0]) * 100 != int(cpu[1]) * cpu_percent
    ):
        raise ValueError("kernel CPU quota differs from the owner request")
    status = [
        line.split(":", 1)[1].strip()
        for line in _read("/proc/self/status").splitlines()
        if line.startswith("NoNewPrivs:")
    ]
    if status != ["1"]:
        raise ValueError("NoNewPrivileges is not active in this process")
    network = _verify_unix_only() if unix_only else None
    if _read("/proc/self/cgroup") != membership:
        raise ValueError("cgroup membership changed during observation")
    result = {
        "pid": os.getpid(),
        "unit": unit + ".service",
        "cgroup": group,
        "limits": facts,
        "no_new_privileges": True,
        "scope": "Current visible cgroup-v2 leaf and process status; not a sandbox or cleanup verdict.",
    }
    if network is not None:
        result["unix_only_probe"] = network
    return result
