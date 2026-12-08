"""Thin, private JSON bridge to one explicitly selected external Scout library.

Scout remains the scheduler, provider client, queue and accounting authority.
This file contains no model client. Read actions do not initialize Scout state.

The client owns profiles and transport; this bridge checks the selected host's
library and runtime, then calls Scout. Keep it self-contained: SSH sends this
file over stdin, so its helpers must not depend on other packaged skill files.
"""

from contextlib import closing, contextmanager
import ast
import copy
import errno
import hashlib
import importlib
import inspect
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
from typing import NamedTuple
import uuid


_CHILDREN = []  # Reap only children created by this in-process bridge instance.


class BridgeError(ValueError):
    pass


class _ServicePlan(NamedTuple):
    """A validated launch plan and its unchanged source/binding metadata."""

    settings: dict
    path: Path
    contents: dict
    sha256: str
    argv: list
    args: object


def _path(value, label, *, exists=False, preserve=False):
    if not isinstance(value, str) or not Path(value).is_absolute():
        raise BridgeError(f"{label} must be an absolute path")
    path = Path(value)
    if preserve:
        if exists and not path.exists():
            raise BridgeError(f"{label} does not exist")
        return path  # Invoking a venv's symlink is not equivalent to its target.
    return path.resolve(strict=exists)


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _json_file(path):
    if path.stat().st_size > 2_000_000:
        raise BridgeError("JSON file exceeds the bridge's read bound")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise BridgeError("expected a JSON object")
    return value


def _artifact(root, name):
    path = root / name
    if not path.exists():
        return None
    if path.resolve().parent != root or not path.is_file():
        raise BridgeError("state artifact is not a regular file in the selected root")
    return _json_file(path)


@contextmanager
def _library(path):
    # This bridge is normally a fresh subprocess. Refuse mixed library imports
    # when dispatch() is reused in a long-lived Python process.
    if not path.is_dir() or not (path / "kimi_scout.py").is_file():
        raise BridgeError("select an existing Scout scripts library")
    names = {p.stem for p in path.glob("*.py")}
    for name in names:
        loaded = sys.modules.get(name)
        if loaded is not None and Path(getattr(loaded, "__file__", "")).resolve() != path / (name + ".py"):
            raise BridgeError("a different Scout library is already imported")
    original = sys.path[:]
    sys.path.insert(0, str(path))
    try:
        def load(name):
            if name not in names:
                raise BridgeError("required module missing from selected Scout library")
            module = importlib.import_module(name)
            if Path(module.__file__).resolve() != path / (name + ".py"):
                raise BridgeError("Scout module resolved outside the selected library")
            return module
        yield load
    finally:
        sys.path[:] = original


def _file_lock(stream, *, unlock=False):
    stream.seek(0)
    if os.name == "nt":
        import msvcrt
        msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK if unlock else msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(stream, fcntl.LOCK_UN if unlock else fcntl.LOCK_EX | fcntl.LOCK_NB)


def _runner_lock(root):
    """Momentarily probe the existing OS lock; never create or write its file."""
    path = root / "runner.lock"
    if not path.exists():
        return "MISSING"
    if path.resolve().parent != root or not path.is_file():
        return "UNKNOWN"
    try:
        with path.open("r+b") as stream:
            try:
                _file_lock(stream)
            except OSError as error:
                return "HELD" if error.errno in (errno.EACCES, errno.EAGAIN) else "UNKNOWN"
            _file_lock(stream, unlock=True)
        return "FREE"
    except OSError:
        return "UNKNOWN"


@contextmanager
def _control(root):
    # Serialize only bridge mutations, not Scout work. Scout retains runner.lock.
    path = root / "contributor-control.lock"
    if path.resolve().parent != root:
        raise BridgeError("control lock escapes the selected root")
    with path.open("a+b") as stream:
        if stream.tell() == 0:
            stream.write(b"0")
            stream.flush()
        try:
            _file_lock(stream)
        except OSError:
            raise BridgeError("another bridge control request is in progress") from None
        try:
            yield
        finally:
            _file_lock(stream, unlock=True)


def _process(pid):
    """Observe PID plus creation identity; never signal/kill a process on Windows."""
    result = {"pid": pid, "alive": False, "identity": None, "executable": None}
    if type(pid) is not int or pid <= 0:
        return result
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes as w
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes, kernel.OpenProcess.restype = [w.DWORD, w.BOOL, w.DWORD], w.HANDLE
        kernel.GetExitCodeProcess.argtypes = [w.HANDLE, ctypes.POINTER(w.DWORD)]
        kernel.GetProcessTimes.argtypes = [w.HANDLE] + [ctypes.POINTER(w.FILETIME)] * 4
        kernel.QueryFullProcessImageNameW.argtypes = [w.HANDLE, w.DWORD, w.LPWSTR, ctypes.POINTER(w.DWORD)]
        kernel.CloseHandle.argtypes = [w.HANDLE]
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            result["alive"] = False if ctypes.get_last_error() == 87 else None
            return result
        try:
            code = w.DWORD()
            result["alive"] = code.value == 259 if kernel.GetExitCodeProcess(handle, ctypes.byref(code)) else None
            times = [w.FILETIME() for _ in range(4)]
            if kernel.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
                result["identity"] = str((times[0].dwHighDateTime << 32) | times[0].dwLowDateTime)
            name, size = ctypes.create_unicode_buffer(32768), w.DWORD(32768)
            if kernel.QueryFullProcessImageNameW(handle, 0, name, ctypes.byref(size)):
                result["executable"] = name.value
        finally:
            kernel.CloseHandle(handle)
        return result
    try:
        # Linux is Scout's supported systemd host; /proc supplies identity without
        # treating a recycled PID or a zombie as the original live controller.
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        result.update(alive=fields[0] != "Z", identity=fields[19])
        result["executable"] = os.readlink(f"/proc/{pid}/exe") if result["alive"] else None
    except FileNotFoundError:
        pass
    except (OSError, IndexError):
        result["alive"] = None
    return result


def _status(root, desired, supervisor=None):
    runtime = _artifact(root, "runtime.json")
    startup = _artifact(root, "contributor-start.json")
    lock = _runner_lock(root)
    observed = _process((runtime or {}).get("pid"))
    launched = _process((startup or {}).get("pid"))
    identity = (startup or {}).get("process_identity")
    matched = bool(runtime and startup and identity and runtime.get("pid") == startup.get("pid")
                   and observed["identity"] == identity and observed["alive"] is True)
    heartbeat = (runtime or {}).get("heartbeat_at")
    fresh = type(heartbeat) in (int, float) and 0 <= time.time() - heartbeat <= 180
    supervised = bool(supervisor and supervisor.get("available")
                      and supervisor.get("bound") is True and supervisor.get("ActiveState") == "active"
                      and str((runtime or {}).get("pid")) == supervisor.get("MainPID")
                      and observed["alive"] is True)
    stop = (root / "STOP").exists()
    if lock == "HELD":
        state = "RUNNING" if (matched or supervised) and fresh else "ACTIVE_UNBOUND"
        if stop:
            state = "STOP_REQUESTED"
    elif lock == "UNKNOWN" or observed["alive"] is None or launched["alive"] is None:
        state = "UNKNOWN"
    elif observed["alive"] or launched["alive"]:
        state = "STARTING" if startup and not stop else "UNKNOWN"
    elif startup and startup.get("phase") == "REQUESTED":
        state = "UNKNOWN"
    elif runtime and runtime.get("state") == "STOPPED":
        state = "STOPPED"
    elif runtime or startup:
        state = "INTERRUPTED"
    else:
        state = "IDLE" if (root / "scout.sqlite").is_file() else "UNINITIALIZED"
    return {"state": state, "runner_lock": lock, "runtime": runtime,
            "heartbeat_fresh": fresh, "process": observed, "startup_process": launched,
            "stop_requested": stop, "startup": startup, "identity_matches": matched,
            "supervisor": supervisor, "supervisor_matches_runtime": supervised,
            "desired_argv": desired,
            "desired_matches_startup": desired == startup.get("argv") if startup and desired is not None else None,
            "boundary": "Non-atomic observations; liveness is not provider health or completed work."}


def _legacy_validator(controller):
    """Extract the reviewed older main's argparse prefix and two run guards.

No main branch, initialization, scheduling or provider code is executed. An
unrecognized layout fails closed instead of copying defaults/bounds here.
"""
    def reject():
        raise BridgeError("selected Scout has an unsupported CLI validator layout; inspect its parser before control actions")

    main = getattr(controller, "main", None)
    if not callable(main):
        reject()
    try:
        function = ast.parse(inspect.getsource(main)).body[0]
    except (OSError, TypeError, SyntaxError):
        reject()
    if not isinstance(function, ast.FunctionDef):
        reject()
    prefix, objects, parse_index = [], set(), None
    methods = {"add_argument", "add_parser", "add_subparsers", "add_mutually_exclusive_group"}
    for index, statement in enumerate(function.body):
        if (isinstance(statement, ast.Assign) and len(statement.targets) == 1
                and isinstance(statement.targets[0], ast.Name) and statement.targets[0].id == "args"
                and isinstance(statement.value, ast.Call) and isinstance(statement.value.func, ast.Attribute)
                and isinstance(statement.value.func.value, ast.Name) and statement.value.func.value.id == "parser"
                and statement.value.func.attr == "parse_args"):
            if statement.value.keywords or len(statement.value.args) > 1:
                reject()
            node = copy.deepcopy(statement)
            node.value.args = [ast.Name(id="argv", ctx=ast.Load())]
            prefix.append(node)
            parse_index = index
            break
        if not isinstance(statement, (ast.Assign, ast.Expr)) or not isinstance(statement.value, ast.Call):
            reject()
        for call in (n for n in ast.walk(statement) if isinstance(n, ast.Call)):
            target = call.func
            allowed = isinstance(target, ast.Name) and target.id == "range"
            if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name):
                allowed |= (target.value.id == "argparse" and target.attr == "ArgumentParser")
                allowed |= target.value.id in objects and target.attr in methods
            if not allowed:
                reject()
        if isinstance(statement, ast.Assign):
            if len(statement.targets) != 1 or not isinstance(statement.targets[0], ast.Name):
                reject()
            objects.add(statement.targets[0].id)
        prefix.append(copy.deepcopy(statement))
    if parse_index is None:
        reject()
    tail = function.body[parse_index + 1:]
    if (len(tail) != 2 or ast.unparse(tail[0]) != "args.root = args.root.resolve()"
            or not isinstance(tail[1], ast.Try)):
        reject()
    action_try = tail[1]
    if (action_try.orelse or action_try.finalbody or len(action_try.body) != 3
            or not isinstance(action_try.body[0], ast.If)
            or [ast.unparse(node) for node in action_try.body[1:]] != ["print(dumps(result))", "return 0"]):
        reject()
    branch = action_try.body[0]
    while len(branch.orelse) == 1 and isinstance(branch.orelse[0], ast.If):
        branch = branch.orelse[0]
    run_body = branch.orelse
    if len(run_body) != 4 or ast.unparse(run_body[2]) != "args.return_summary_only = True" or ast.unparse(run_body[3]) != "result = run(args)":
        reject()
    allowed_nodes = (ast.BoolOp, ast.And, ast.Or, ast.UnaryOp, ast.Not, ast.Compare,
                     ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.Eq, ast.NotEq, ast.IfExp,
                     ast.Attribute, ast.Name, ast.Load, ast.Constant, ast.Call)
    for guard in run_body[:2]:
        if (not isinstance(guard, ast.If) or guard.orelse or len(guard.body) != 1
                or not isinstance(guard.body[0], ast.Raise)):
            reject()
        raised = guard.body[0]
        if (raised.cause is not None or not isinstance(raised.exc, ast.Call)
                or not isinstance(raised.exc.func, ast.Name) or raised.exc.func.id != "ValueError"
                or raised.exc.keywords or len(raised.exc.args) != 1
                or not isinstance(raised.exc.args[0], ast.Constant) or not isinstance(raised.exc.args[0].value, str)):
            reject()
        for node in ast.walk(guard.test):
            if not isinstance(node, allowed_nodes):
                reject()
            if isinstance(node, ast.Name) and node.id not in {"args", "getattr"}:
                reject()
            if isinstance(node, ast.Attribute) and (not isinstance(node.value, ast.Name) or node.value.id != "args" or node.attr.startswith("_")):
                reject()
            if isinstance(node, ast.Call) and (not isinstance(node.func, ast.Name) or node.func.id != "getattr" or node.keywords):
                reject()
    extracted = ast.FunctionDef(name="_scout_validate", args=ast.arguments(posonlyargs=[], args=[ast.arg(arg="argv")], kwonlyargs=[], kw_defaults=[], defaults=[]),
        body=prefix + [ast.If(test=ast.Compare(left=ast.Attribute(value=ast.Name(id="args", ctx=ast.Load()), attr="action", ctx=ast.Load()),
                    ops=[ast.Eq()], comparators=[ast.Constant("run")]), body=copy.deepcopy(run_body[:2]), orelse=[]),
                    ast.Return(value=ast.Name(id="args", ctx=ast.Load()))], decorator_list=[])
    module = ast.fix_missing_locations(ast.Module(body=[extracted], type_ignores=[]))
    namespace = dict(main.__globals__)
    exec(compile(module, "<Scout argparse/guard extraction>", "exec"), namespace)
    return namespace["_scout_validate"]


def _validate(controller, argv):
    validator = getattr(controller, "validate_cli_args", None)
    if not callable(validator):
        validator = _legacy_validator(controller)
    try:
        return validator(argv)
    except SystemExit:
        raise BridgeError("Scout rejected run options") from None


def _argv(controller, root, run_args):
    if (not isinstance(run_args, list) or len(run_args) > 128
            or any(not isinstance(s, str) or not s or len(s) > 4096 or "\0" in s for s in run_args)
            or any(s == "run" or s == "--root" or s.startswith("--root=") for s in run_args)):
        raise BridgeError("run_args must contain only Scout run options, without --root/run")
    argv = ["--root", str(root), "run", *run_args]
    args = _validate(controller, argv)
    return argv, args


def _configuration(load, args, root):
    """Read validated configuration, emitting only a small nonsecret summary."""
    result = {"research": None, "model": None}
    if args.research:
        path = (root / args.research).resolve()
        config = load("kimi_scout_research").configuration(path)
        result["research"] = {"path": str(path), "sha256": _sha(path),
                              "repositories": [r["repo"] for r in config["repos"]],
                              "queue_target": config["queue_target"]}
    if args.openai_backend_config:
        config = load("scout_openai_backend").load_config((root / args.openai_backend_config).resolve())
        result["model"] = {key: config[key] for key in ("model", "alias", "api_format", "reasoning_effort", "thinking_mode") if key in config}
    return result


def _service_paths(args):
    # A service's WorkingDirectory need not equal the inbox. Do not reinterpret
    # its relative config paths under the bridge's cwd or guess its environment.
    for name in ("kimi_python", "feeds", "research", "openai_backend_config", "remote_backend"):
        value = getattr(args, name, None)
        if value is not None and not Path(value).is_absolute():
            raise BridgeError("service plan requires absolute interpreter/config paths")


def _service(request, library, root, controller):
    """Read an existing pinned plan; never create a service or alter its argv."""
    service = request.get("service")
    if service is None:
        return None
    if not isinstance(service, dict) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.@-]{0,180}\.service", service.get("unit", "")):
        raise BridgeError("service.unit must be an explicit user service name")
    path = _path(service.get("plan"), "service.plan", exists=True)
    plan = _json_file(path)
    if _path(plan.get("library"), "plan.library", exists=True) != library:
        raise BridgeError("service plan uses a different Scout library")
    hashes = plan.get("source_sha256")
    if not isinstance(hashes, dict) or not {"kimi_scout.py", "kimi_scout_research.py"} <= hashes.keys():
        raise BridgeError("service plan lacks pinned controller/research source identities")
    for name, value in hashes.items():
        if not re.fullmatch(r"[A-Za-z0-9_]+\.py", name) or not isinstance(value, str) or _sha(library / name) != value:
            raise BridgeError("service plan source identity mismatch")
    argv = plan.get("argv")
    if not isinstance(argv, list) or len(argv) > 256 or any(not isinstance(s, str) for s in argv):
        raise BridgeError("invalid service plan argv")
    args = _validate(controller, argv)
    if args.action != "run" or Path(args.root).resolve() != root:
        raise BridgeError("service plan targets a different root/action")
    _service_paths(args)
    if args.openai_backend_config and "scout_openai_backend.py" not in hashes:
        raise BridgeError("service plan lacks its HTTP backend source identity")
    if plan.get("require_knowledge_library") and "knowledge_notes.py" not in hashes:
        raise BridgeError("service plan lacks its knowledge reader source identity")
    return _ServicePlan(service, path, plan, _sha(path), argv, args)


def _systemctl(service, verb):
    if not sys.platform.startswith("linux"):
        raise BridgeError("systemd user services require a Linux Scout host")
    env = os.environ.copy()
    if service.get("xdg_runtime_dir"):
        env["XDG_RUNTIME_DIR"] = str(_path(service["xdg_runtime_dir"], "xdg_runtime_dir", exists=True))
    args = ["systemctl", "--user", verb, service["unit"]]
    if verb == "show":
        args += ["--property=Restart,MainPID,ActiveState,ExecStart"]
    result = subprocess.run(args, env=env, capture_output=True, text=True, timeout=20, check=False)
    if result.returncode:
        raise BridgeError("systemctl request failed; inspect the owned service locally")
    return dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)


def _service_binding(service, library, python):
    """Accept one unambiguous systemd argv rendering, never substring-match it.

Unusual quoting/escaping or multiple ExecStart commands require owner inspection.
The private full command is deliberately excluded from the response.
"""
    result = {"unit": service["unit"], "available": False, "bound": False}
    try:
        info = _systemctl(service, "show")
        result.update(available=True, **{key: info.get(key) for key in ("Restart", "MainPID", "ActiveState")})
        command = info.get("ExecStart", "")
        match = re.fullmatch(r"\{ path=([^;{}\r\n]+?) ; argv\[\]=([^;{}\r\n]+?) ; ignore_errors=(?:yes|no) ; [^{}\r\n]* \}", command)
        if not match or any(char in match[2] for char in "\\\"'"):
            raise BridgeError("unsupported or ambiguous service ExecStart rendering")
        words = match[2].split()
        if not words or Path(match[1]) != python or Path(words.pop(0)) != python:
            raise BridgeError("service uses a different interpreter")
        flags = []
        while words and words[0].startswith("-"):
            flags.append(words.pop(0))
        if any(flag not in {"-I", "-B", "-u"} for flag in flags) or len(flags) != len(set(flags)):
            raise BridgeError("unsupported service interpreter options")
        launcher = _path(service.get("launcher", str(library / "scout_runtime_entry.py")), "service.launcher", exists=True, preserve=True)
        if not words or Path(words.pop(0)) != launcher:
            raise BridgeError("service uses a different launcher")
        if len(words) not in (2, 4):
            raise BridgeError("unsupported service launcher arguments")
        options = {}
        for index in range(0, len(words), 2):
            key, value = words[index:index + 2]
            if key not in {"--plan", "--proof-directory"} or key in options or not Path(value).is_absolute():
                raise BridgeError("ambiguous service launcher arguments")
            options[key] = value
        if "--plan" not in options or Path(options["--plan"]) != Path(service["plan"]):
            raise BridgeError("service uses a different plan")
        digest = _sha(launcher)
        if service.get("launcher_sha256") is not None and service["launcher_sha256"] != digest:
            raise BridgeError("service launcher source identity mismatch")
        result.update(bound=True, launcher=str(launcher), launcher_sha256=digest)
    except (BridgeError, OSError, subprocess.TimeoutExpired) as error:
        result["reason"] = str(error) if isinstance(error, BridgeError) else "service binding is unavailable"
    return result


def _write_json(path, value, *, expected=None):
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with temporary.open("x", encoding="utf-8") as stream:
            json.dump(value, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
        if expected is not None and _sha(path) != expected:
            raise BridgeError("configuration changed; reread before configuring")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _select_run_options(request, action, controller, root, service):
    """Reads use the managed plan; only validation/control may propose new argv."""
    plan_actions = {"configuration", "status", "stop", "observations", "leads",
                    "knowledge", "inspect", "submit", "job"}
    if service and action in plan_actions:
        return service.argv, service.args
    if "run_args" in request:
        return _argv(controller, root, request["run_args"])
    if service:
        return service.argv, service.args
    return None, None


def _configure_service(request, service, argv, parsed):
    """Save next-start arguments while retaining every other pinned plan field.

The caller holds the bridge control lock. The digest also detects edits made
outside that lock; changing the plan does not restart or hot-reload Scout.
"""
    if not service or "run_args" not in request:
        raise BridgeError("configure requires an existing service plan and explicit run_args")
    expected = request.get("expected_plan_sha256")
    if expected != service.sha256:
        raise BridgeError("configuration changed; reread before configuring")
    if parsed.openai_backend_config and "scout_openai_backend.py" not in service.contents["source_sha256"]:
        raise BridgeError("new backend is not pinned by the existing service plan")
    updated = dict(service.contents, argv=argv)
    _write_json(service.path, updated, expected=expected)
    return {"state": "CONFIGURED_PENDING_RESTART", "plan_sha256": _sha(service.path),
            "argv": argv, "applied_to_running_process": False}


def _stop_controller(root, argv):
    """Request Scout's existing drain behavior; a written STOP is not an exit."""
    stop = root / "STOP"
    if stop.resolve().parent != root:
        raise BridgeError("STOP escapes the selected root")
    stop.write_text("stop requested\n", encoding="utf-8")
    return {"state": "STOP_REQUESTED", "status": _status(root, argv)}


def _start_detached(root, library, python, argv):
    """Launch the original controller without keeping this bridge alive."""
    paths = [root / "contributor.stdout.log", root / "contributor.stderr.log"]
    if any(path.resolve().parent != root for path in paths):
        raise BridgeError("startup logs escape the selected root")
    env = os.environ.copy()
    for key in ("PYTHONPATH", "PYTHONSTARTUP", "PYTHONINSPECT"):
        env.pop(key, None)
    options = ({"creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP}
               if os.name == "nt" else {"start_new_session": True})
    command = [str(python), "-B", str(library / "kimi_scout.py"), *argv]
    receipt = None
    if os.name == "nt":
        # A Windows venv launcher is not the interpreter PID. The selected
        # interpreter reports itself before running the unchanged controller.
        receipt = root / f"contributor-launch-{uuid.uuid4().hex}.json"
        bootstrap = """
import ctypes, json, os, runpy, sys
from ctypes import wintypes as w
kernel = ctypes.WinDLL('kernel32', use_last_error=True)
kernel.GetCurrentProcess.restype = w.HANDLE
kernel.GetProcessTimes.argtypes = [w.HANDLE] + [ctypes.POINTER(w.FILETIME)] * 4
times = [w.FILETIME() for _ in range(4)]
if not kernel.GetProcessTimes(kernel.GetCurrentProcess(), *(ctypes.byref(t) for t in times)):
    raise OSError('Controller creation identity is unavailable')
identity = str((times[0].dwHighDateTime << 32) | times[0].dwLowDateTime)
with open(sys.argv[1], 'x', encoding='utf-8') as stream:
    json.dump({'pid': os.getpid(), 'parent_pid': os.getppid(), 'identity': identity}, stream)
sys.argv = sys.argv[2:]
sys.path[0] = os.path.dirname(sys.argv[0])
runpy.run_path(sys.argv[0], run_name='__main__')
"""
        command = [str(python), "-B", "-c", bootstrap, str(receipt), *command[2:]]
    with paths[0].open("ab") as out, paths[1].open("ab") as err:
        child = subprocess.Popen(command,
                                 cwd=root, env=env, stdin=subprocess.DEVNULL,
                                 stdout=out, stderr=err, **options)
    _CHILDREN.append(child)
    if receipt is not None:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                report = _json_file(receipt)
            except (FileNotFoundError, ValueError):
                if child.poll() is not None:
                    break
                time.sleep(0.05)
                continue
            pid = report.get("pid")
            if type(pid) is not int or pid <= 0 or (
                    pid != child.pid and report.get("parent_pid") != child.pid):
                raise BridgeError("controller launch identity mismatch; inspect without retrying")
            observed = _process(pid)
            if (not report.get("identity") or observed["alive"] is not True
                    or observed["identity"] != report["identity"]):
                raise BridgeError("controller creation identity mismatch; inspect without retrying")
            receipt.unlink()
            return pid, observed["identity"]
        raise BridgeError("controller launch acknowledgement missing; inspect without retrying")
    return child.pid, _process(child.pid)["identity"]


def _start_controller(root, library, python, argv, *, service, binding, resume):
    """Start once under the caller's control lock, retaining uncertain outcomes.

Record REQUESTED before launching. If transport or launch fails after a process
may have started, the next request must inspect that record instead of replaying.
"""
    current = _status(root, argv)
    if current["state"] not in {"IDLE", "STOPPED", "INTERRUPTED"}:
        raise BridgeError("controller is active or outcome is unknown; inspect status without retrying")
    if service and argv != service.argv:
        raise BridgeError("desired run_args differ from the service plan; configure explicitly first")
    if service and binding.get("Restart") != "no":
        raise BridgeError("service must use Restart=no for STOP/drain semantics")
    stop = root / "STOP"
    if stop.exists():
        if resume is not True:
            raise BridgeError("STOP exists; explicit resume=true is required")
        if stop.resolve().parent != root or not stop.is_file():
            raise BridgeError("invalid STOP control file")
        stop.unlink()
    record = {"library": str(library), "python": str(python), "argv": argv,
              "controller_sha256": _sha(library / "kimi_scout.py"), "started_at": time.time(),
              "pid": None, "process_identity": None, "phase": "REQUESTED",
              "service": service.settings["unit"] if service else None}
    _write_json(root / "contributor-start.json", record)
    if service:
        _systemctl(service.settings, "start")
        info = _systemctl(service.settings, "show")
        record["pid"] = int(info.get("MainPID", "0")) or None
        record["process_identity"] = _process(record["pid"])["identity"]
    else:
        record["pid"], record["process_identity"] = _start_detached(root, library, python, argv)
    record["phase"] = "STARTED" if record["pid"] else "REQUESTED"
    _write_json(root / "contributor-start.json", record)
    return {"state": "STARTING", "startup": record,
            "boundary": "Confirm matching PID/creation identity, live runner lock and heartbeat via status."}


def _compat_followup_marker(db, identity, raw_packet):
    # Match Scout's scout_owner_intake.py metadata semantics on older libraries.
    if not isinstance(raw_packet, str) or len(raw_packet.encode()) > 262144:
        return None
    try:
        packet = json.loads(raw_packet)
    except ValueError:
        return None
    if not isinstance(packet, dict):
        return None
    repo, research = packet.get("repo"), packet.get("research")
    if not (isinstance(repo, str) and re.fullmatch(r"[\w.-]+/[\w.-]+", repo) and isinstance(research, dict)):
        return None
    depth, chain_root = research.get("depth", 0), research.get("root_job_id") or identity
    if type(depth) is not int or not 0 <= depth < 2 or not isinstance(chain_root, str) or len(chain_root) > 128:
        return None
    number = packet.get("focus_issue")
    chain = (f"issue:{repo}:{number}" if type(number) is int and number > 0
             and research.get("owner_wait_reopened") is not True else chain_root)
    key = f"followup:{chain}:{depth + 1}"
    row = db.execute("SELECT job FROM research_seen WHERE key=?", (key,)).fetchone()
    job = None
    if row and isinstance(row[0], str) and re.fullmatch(r"[0-9a-f]{24}", row[0]):
        linked = db.execute("SELECT state FROM jobs WHERE id=?", (row[0],)).fetchone()
        job = {"id": row[0], "state": linked[0]} if linked else None
    return {"key": key, "recorded": row is not None, "linked_source_job": job}


def _inspect_sources_compat(root, source_ids):
    """Read-only compatibility with Scout scout_owner_intake.inspect_sources.

Used only when that helper file is absent from the selected deployed library.
Preserves its 100-ID, 32-child and 256-KiB packet bounds and chain semantics.
"""
    if (not isinstance(source_ids, (list, tuple)) or not 1 <= len(source_ids) <= 100
            or any(not isinstance(s, str) or not s or len(s) > 128 for s in source_ids)):
        raise BridgeError("supply 1..100 explicit source IDs, each at most 128 characters")
    root = Path(root).resolve()
    database = root / "scout.sqlite"
    if not database.is_file():
        raise BridgeError("existing Scout database required")
    records = []
    parent = "CASE WHEN json_valid(packet) THEN json_extract(packet,'$.research.parent_job_id') END"
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        has_seen = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='research_seen'").fetchone() is not None
        for identity in dict.fromkeys(source_ids):
            row = db.execute("SELECT state, CASE WHEN length(packet)<=262144 THEN packet END FROM jobs WHERE id=?", (identity,)).fetchone()
            count, nonfailed = db.execute(f"SELECT count(*),coalesce(sum(state!='FAILED'),0) FROM jobs WHERE {parent}=?", (identity,)).fetchone()
            children = db.execute(f"SELECT id,state FROM jobs WHERE {parent}=? ORDER BY finished DESC,id LIMIT 32", (identity,)).fetchall()
            records.append({"source_id": identity, "state": row[0] if row else None,
                "direct_followup_count": count, "has_nonfailed_direct_followup": bool(nonfailed),
                "direct_followups": [{"id": key, "state": state} for key, state in children],
                "followups_truncated": count > len(children), "delivery": [],
                "followup_marker": _compat_followup_marker(db, identity, row[1]) if row and has_seen else None})
    delivery = root / "delivery" / "delivery.sqlite"
    if delivery.is_file():
        with closing(sqlite3.connect(delivery.as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("PRAGMA query_only=ON")
            for record in records:
                rows = db.execute("SELECT id,state FROM delivery WHERE source_job_id=? ORDER BY id", (record["source_id"],)).fetchall()
                record["delivery"] = [{"id": key, "state": state} for key, state in rows]
    return {"records": records,
        "boundary": "Direct-chain metadata only. Use select_leads for actual eligibility; "
                    "markers/linked evidence are not direct children, stop reasons or native verdicts. "
                    "A missing/null link is unknown; a NO_LEAD child is not a native no-bug verdict. "
                    "No queue changes or model calls."}


def dispatch(request):
    """Dispatch one explicit JSON request; callers own transport/authorization."""
    if not isinstance(request, dict):
        raise BridgeError("request must be an object")
    _CHILDREN[:] = [child for child in _CHILDREN if child.poll() is None]
    action = request.get("action")
    allowed = {"validate", "configuration", "configure", "init", "status", "start", "stop", "observations", "leads", "knowledge", "inspect", "submit", "job"}
    if action not in allowed:
        raise BridgeError("unknown Scout bridge action")
    library = _path(request.get("library"), "library", exists=True)
    root = _path(request.get("root"), "root")
    python = _path(request.get("python"), "python", exists=True, preserve=True)
    if not python.is_file():
        raise BridgeError("python must select an interpreter file")
    with _library(library) as load:
        controller = load("kimi_scout")
        service = _service(request, library, root, controller)
        argv, parsed = _select_run_options(request, action, controller, root, service)
        if action in {"validate", "configuration", "configure", "start"} and parsed is None:
            raise BridgeError("supply run_args or an existing service plan")
        if action in {"validate", "configuration", "configure", "start"}:
            if service:
                _service_paths(parsed)
            config = _configuration(load, parsed, root)
            config.update(argv=argv, library=str(library), python=str(python), root=str(root),
                          run_args=argv[argv.index("run") + 1:], plan_sha256=service.sha256 if service else None)
            binding = _service_binding(service.settings, library, python) if service else None
            config["service_binding"] = binding
            if service and action in {"start", "configure"} and not binding["bound"]:
                raise BridgeError("service is not bound to the selected interpreter, launcher and plan")
            if action in {"validate", "configuration"}:
                return {"state": "VALIDATED", **config, "applied_to_running_process": False}
        if action == "status":
            supervisor = _service_binding(service.settings, library, python) if service else None
            return _status(root, argv, supervisor)
        if action == "init":
            if root.exists() and _status(root, argv)["state"] not in {"UNINITIALIZED", "IDLE", "STOPPED", "INTERRUPTED"}:
                raise BridgeError("cannot initialize an active or unknown controller")
            controller.initialize(root)
            return {"state": "INITIALIZED", "root": str(root)}
        if action == "knowledge":
            return load("knowledge_notes").search(request.get("query", ""), limit=request.get("limit", 3))
        if not (root / "scout.sqlite").is_file():
            raise BridgeError("existing Scout database required; initialize explicitly")
        if action == "observations":
            return load("scout_observations").observations(root, limit=request.get("limit", 8), since=request.get("since"))
        if action == "leads":
            # Keep selection and context-admission rules in the actual Scout.
            # Omit unused options for compatibility with pinned older readers.
            options = {key: request[key] for key in ("exclude_source_ids", "include_needs_context")
                       if key in request}
            return {"leads": load("kimi_scout_delivery_source").select_leads(root, request.get("limit", 20), owner_review=True,
                    repositories=request.get("repositories"), source_ids=request.get("source_ids"), **options)}
        if action == "inspect":
            if not (library / "scout_owner_intake.py").is_file():
                return _inspect_sources_compat(root, request.get("source_ids"))
            return load("scout_owner_intake").inspect_sources(root, request.get("source_ids"))
        if action == "job":
            return load("kimi_scout_dashboard").Inbox(root).detail(request.get("source_id", ""))
        if action == "submit":
            packet = request.get("packet")
            if not isinstance(packet, dict):
                raise BridgeError("submit requires an existing reviewed public packet object")
            return {"state": "ENQUEUED_OR_EXISTING", "source_id": controller.enqueue(root, packet)}
        with _control(root):
            if action == "configure":
                return _configure_service(request, service, argv, parsed)
            if action == "stop":
                return _stop_controller(root, argv)
            return _start_controller(root, library, python, argv, service=service,
                                     binding=binding, resume=request.get("resume"))


def main():
    try:
        raw = globals().get("_SCOUT_REQUEST_JSON")
        if raw is None:
            raw = sys.stdin.read(2_000_001)
        if not isinstance(raw, str) or len(raw) > 2_000_000:
            raise BridgeError("request exceeds the bridge's input bound")
        result = dispatch(json.loads(raw))
    except (BridgeError, ValueError, OSError, KeyError, TypeError, ImportError, sqlite3.Error, subprocess.SubprocessError) as error:
        # Do not echo arbitrary config/credential content from dependency errors.
        message = str(error) if isinstance(error, BridgeError) else "Scout request failed validation or local I/O; inspect the selected backend privately"
        print(json.dumps({"ok": False, "error": message}, ensure_ascii=True))
        return 2
    print(json.dumps({"ok": True, "result": result}, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
