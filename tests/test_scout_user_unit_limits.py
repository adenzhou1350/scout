"""Owner CPU-unit planning and sampled kernel-limit controls, offline."""

import errno
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import scout_user_unit_limits as units

UNIT = "scout-fixed-cpu-check"
GROUP = "/user.slice/user-1000.slice/user@1000.service/app.slice/" + UNIT + ".service"


class UserUnitLimitsTests(unittest.TestCase):
    def setUp(self):
        # The cgroup reader and family probes below simulate Linux on Windows.
        unix_family = patch.object(units.socket, "AF_UNIX", 1, create=True)
        unix_family.start()
        self.addCleanup(unix_family.stop)
        self.facts = {
            "/proc/self/cgroup": "0::" + GROUP + "\n",
            "/proc/self/status": "Name:\tpython3\nNoNewPrivs:\t1\n",
        }
        for name, value in {
            "memory.max": str(512 * 1024**2),
            "memory.swap.max": "0",
            "pids.max": "64",
            "cpu.max": "100000 100000",
        }.items():
            self.facts["/sys/fs/cgroup" + GROUP + "/" + name] = value + "\n"

    def verify(self, **kwargs):
        with patch.object(units, "_read", side_effect=self.facts.__getitem__):
            return units.verify_current_limits(
                UNIT, memory_mib=512, cpu_percent=100, tasks=64, **kwargs
            )

    def test_argv_is_literal_waited_bounded_and_does_not_mutate_command(self):
        command = ["/usr/bin/python3", "-c", "print('$HOME; not a shell')"]
        before = list(command)
        argv = units.unit_argv(
            UNIT, command, memory_mib=512, cpu_percent=75, tasks=64, wall_seconds=30
        )
        self.assertEqual(command, before)
        self.assertEqual(argv[-4:], ["--", *command])
        for value in (
            "--user",
            "--wait",
            "--pipe",
            "--collect",
            "--quiet",
            "--unit=" + UNIT,
            "MemoryMax=512M",
            "MemorySwapMax=0",
            "TasksMax=64",
            "CPUQuota=75%",
            "RuntimeMaxSec=30s",
            "TimeoutStopSec=1s",
            "KillMode=control-group",
            "NoNewPrivileges=yes",
        ):
            self.assertIn(value, argv)

    def test_invalid_units_and_budgets_refuse_before_reading(self):
        with patch.object(units, "_read") as read:
            for value in (
                "other.service",
                "--unit=x",
                "../x",
                "a/b",
                "a\n",
                "A",
                "a" * 97,
                None,
            ):
                with self.subTest(unit=value), self.assertRaises(ValueError):
                    units.verify_current_limits(
                        value, memory_mib=512, cpu_percent=100, tasks=64
                    )
            for field in ("memory_mib", "cpu_percent", "tasks", "wall_seconds"):
                for value in (True, 0, -1, 1.5, "1"):
                    args = {
                        "memory_mib": 512,
                        "cpu_percent": 100,
                        "tasks": 64,
                        "wall_seconds": 30,
                    }
                    args[field] = value
                    with (
                        self.subTest(field=field, value=value),
                        self.assertRaises(ValueError),
                    ):
                        units.unit_argv(UNIT, ["python3"], **args)
            read.assert_not_called()

    def test_invalid_command_never_becomes_shell_text(self):
        for command in ("echo hello", [], [""], ["python3", None], ["x\0y"]):
            with self.subTest(command=command), self.assertRaises(ValueError):
                units.unit_argv(
                    UNIT,
                    command,
                    memory_mib=512,
                    cpu_percent=100,
                    tasks=64,
                    wall_seconds=30,
                )

    def test_empty_argument_is_preserved_as_a_literal_argument(self):
        argv = units.unit_argv(
            UNIT,
            ["python3", "-c", ""],
            memory_mib=512,
            cpu_percent=100,
            tasks=64,
            wall_seconds=30,
        )
        self.assertEqual(argv[-3:], ["python3", "-c", ""])

    def test_current_leaf_and_process_are_observed(self):
        actual = self.verify()
        self.assertEqual(actual["cgroup"], GROUP)
        self.assertEqual(actual["unit"], UNIT + ".service")
        self.assertTrue(actual["no_new_privileges"])
        self.assertEqual(actual["limits"]["memory.swap.max"], "0")

    def test_wrong_or_unsafe_memberships_refuse(self):
        for group in (
            "/other.service",
            GROUP + "/child",
            GROUP.replace("app.slice", ".."),
            GROUP.replace("app.slice", "."),
            GROUP.replace("/app.slice/", "//"),
            "relative",
        ):
            with self.subTest(group=group):
                self.facts["/proc/self/cgroup"] = "0::" + group + "\n"
                with self.assertRaises(ValueError):
                    self.verify()

    def test_missing_or_duplicate_v2_membership_refuses(self):
        for value in ("1:memory:/x\n", "", "0::" + GROUP + "\n0::" + GROUP + "\n"):
            with self.subTest(value=value):
                self.facts["/proc/self/cgroup"] = value
                with self.assertRaises(ValueError):
                    self.verify()

    def test_infinite_or_different_memory_swap_tasks_refuse(self):
        for name, value in (
            ("memory.max", "max"),
            ("memory.max", str(1024**3)),
            ("memory.swap.max", "max"),
            ("memory.swap.max", "1"),
            ("pids.max", "max"),
            ("pids.max", "128"),
        ):
            path = "/sys/fs/cgroup" + GROUP + "/" + name
            with (
                self.subTest(name=name, value=value),
                patch.dict(self.facts, {path: value}),
                self.assertRaises(ValueError),
            ):
                self.verify()

    def test_cpu_ratio_is_compared_without_assuming_one_period(self):
        path = "/sys/fs/cgroup" + GROUP + "/cpu.max"
        self.facts[path] = "200000 200000"
        self.verify()
        for value in (
            "max 100000",
            "50000 100000",
            "100000 0",
            "100000",
            "x y",
            "+1 +1",
        ):
            with self.subTest(value=value):
                self.facts[path] = value
                with self.assertRaises(ValueError):
                    self.verify()

    def test_no_new_privileges_missing_false_or_ambiguous_refuses(self):
        for value in ("", "NoNewPrivs:\t0\n", "NoNewPrivs:\t1\nNoNewPrivs:\t1\n"):
            with self.subTest(value=value):
                self.facts["/proc/self/status"] = value
                with self.assertRaises(ValueError):
                    self.verify()

    def test_membership_move_is_not_reported_as_stable(self):
        calls = 0

        def read(path):
            nonlocal calls
            if path == "/proc/self/cgroup":
                calls += 1
                if calls == 2:
                    return "0::/different.service\n"
            return self.facts[path]

        with (
            patch.object(units, "_read", side_effect=read),
            self.assertRaises(ValueError),
        ):
            units.verify_current_limits(UNIT, memory_mib=512, cpu_percent=100, tasks=64)

    def test_missing_kernel_file_is_not_a_success(self):
        with (
            patch.object(units, "_read", side_effect=OSError("unavailable")),
            self.assertRaises(OSError),
        ):
            units.verify_current_limits(UNIT, memory_mib=512, cpu_percent=100, tasks=64)

    def test_unix_only_builder_requests_family_filter_before_command(self):
        argv = units.unit_argv(
            UNIT,
            ["python3", "-B", "worker.py"],
            memory_mib=512,
            cpu_percent=100,
            tasks=64,
            wall_seconds=30,
            unix_only=True,
        )
        self.assertLess(argv.index("RestrictAddressFamilies=AF_UNIX"), argv.index("--"))
        ordinary = units.unit_argv(
            UNIT,
            ["python3"],
            memory_mib=512,
            cpu_percent=100,
            tasks=64,
            wall_seconds=30,
        )
        self.assertNotIn("RestrictAddressFamilies=AF_UNIX", ordinary)

    def test_network_option_is_literal_boolean_before_any_probe(self):
        with patch.object(units, "_read") as read:
            for value in (None, "yes", 1, 0, [], {}):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    units.verify_current_limits(
                        UNIT,
                        memory_mib=512,
                        cpu_percent=100,
                        tasks=64,
                        unix_only=value,
                    )
                with self.subTest(builder=value), self.assertRaises(ValueError):
                    units.unit_argv(
                        UNIT,
                        ["python3"],
                        memory_mib=512,
                        cpu_percent=100,
                        tasks=64,
                        wall_seconds=30,
                        unix_only=value,
                    )
            read.assert_not_called()

    def test_ordinary_limit_check_does_not_probe_sockets(self):
        with patch.object(units, "_verify_unix_only") as probe:
            self.assertNotIn("unix_only_probe", self.verify())
            probe.assert_not_called()

    def test_actual_denial_and_owned_unix_pair_are_required(self):
        left, right = MagicMock(), MagicMock()
        right.recv.return_value = b"scout-unit-canary"
        with (
            patch.object(
                units.socket,
                "socket",
                side_effect=[
                    OSError(errno.EAFNOSUPPORT, "blocked"),
                    OSError(errno.EPERM, "blocked"),
                ],
            ) as create,
            patch.object(
                units.socket, "socketpair", return_value=(left, right)
            ) as pair,
        ):
            result = self.verify(unix_only=True)["unix_only_probe"]
        self.assertEqual(
            result["new_ip_socket_denial_errno"],
            {"ipv4": errno.EAFNOSUPPORT, "ipv6": errno.EPERM},
        )
        self.assertTrue(result["private_unix_socketpair"])
        self.assertEqual(create.call_count, 2)
        pair.assert_called_once_with(units.socket.AF_UNIX, units.socket.SOCK_STREAM)
        left.__exit__.assert_called_once()
        right.__exit__.assert_called_once()

    def test_an_available_ip_socket_is_closed_and_refused(self):
        for family in ("ipv4", "ipv6"):
            available = MagicMock()
            effects = (
                [available]
                if family == "ipv4"
                else [
                    OSError(errno.EAFNOSUPPORT, "blocked"),
                    available,
                ]
            )
            with (
                self.subTest(family=family),
                patch.object(units.socket, "socket", side_effect=effects),
                patch.object(units.socket, "socketpair") as pair,
                self.assertRaisesRegex(ValueError, f"new {family} sockets remain"),
            ):
                self.verify(unix_only=True)
            available.__exit__.assert_called_once()
            pair.assert_not_called()

    def test_resource_errors_are_not_network_isolation(self):
        with (
            patch.object(
                units.socket, "socket", side_effect=OSError(errno.EMFILE, "fds")
            ),
            self.assertRaisesRegex(ValueError, "unrelated reason"),
        ):
            self.verify(unix_only=True)

    def test_missing_unix_family_refuses_before_socket_creation(self):
        with (
            patch.object(units.socket, "AF_UNIX", None),
            patch.object(units.socket, "socket") as create,
            self.assertRaisesRegex(ValueError, "Unix sockets are unavailable"),
        ):
            self.verify(unix_only=True)
        create.assert_not_called()

    def test_unix_ipc_failure_and_wrong_response_refuse(self):
        for fail_pair in (True, False):
            left, right = MagicMock(), MagicMock()
            right.recv.return_value = b"wrong"
            with (
                self.subTest(fail_pair=fail_pair),
                patch.object(
                    units.socket,
                    "socket",
                    side_effect=OSError(errno.EAFNOSUPPORT, "blocked"),
                ),
                patch.object(
                    units.socket,
                    "socketpair",
                    side_effect=OSError("no IPC") if fail_pair else None,
                    return_value=(left, right),
                ),
                self.assertRaises((OSError, ValueError)),
            ):
                self.verify(unix_only=True)


if __name__ == "__main__":
    unittest.main()
