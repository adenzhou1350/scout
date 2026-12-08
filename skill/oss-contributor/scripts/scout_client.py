#!/usr/bin/env python3
"""Operate an explicitly bound Scout instance; keep its model and scheduler.

CLI parsing, private profiles and one-attempt transport live here. Host-side
validation and Scout calls live in the self-contained scout_bridge.py.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shlex
import subprocess
import tempfile


MUTATIONS = {"init", "start", "stop", "configure", "submit"}
OPTIONS = {
    "hours", "concurrency", "max-jobs", "token-budget", "output-tokens", "timeout",
    "poll-seconds", "error-cooldown-seconds", "min-free-memory-mb", "worker-memory-mb",
    "min-free-disk-mb", "provider-circuit-key", "kimi-python", "research", "feeds",
    "openai-backend-config", "remote-backend",
}
BOOL_OPTIONS = {"github-auth", "review-priority", "resident-backend"}


def default_profile() -> Path:
    explicit = os.environ.get("OSS_CONTRIBUTOR_SCOUT_PROFILE")
    if explicit:
        return Path(explicit).expanduser()
    home = Path(os.environ["CODEX_HOME"]) if os.environ.get("CODEX_HOME") else Path.home() / ".codex"
    return home / "oss-contributor" / "scout.json"


def absolute_path(value):
    return isinstance(value, str) and "\0" not in value and (
        PurePosixPath(value).is_absolute() or PureWindowsPath(value).is_absolute()
    )


def validate_profile(profile):
    allowed = {"version", "transport", "python", "library", "root", "run_args", "ssh", "service"}
    if not isinstance(profile, dict) or set(profile) - allowed or profile.get("version") != 1:
        raise ValueError("profile needs version=1 and only documented connection fields")
    if profile.get("transport") not in {"local", "ssh"}:
        raise ValueError("transport must be local or ssh")
    for name in ("python", "library", "root"):
        if not absolute_path(profile.get(name)):
            raise ValueError(f"{name} must be an explicit absolute path")
    arguments = profile.get("run_args")
    if arguments is not None and (not isinstance(arguments, list) or len(arguments) > 256
            or any(not isinstance(value, str) or "\0" in value or len(value) > 4096 for value in arguments)):
        raise ValueError("run_args must be a bounded argument list, not shell text")
    if profile["transport"] == "ssh":
        ssh = profile.get("ssh")
        if not isinstance(ssh, dict) or set(ssh) - {"host", "config"}:
            raise ValueError("ssh requires host and an optional existing config path")
        host = ssh.get("host")
        if not isinstance(host, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.@:-]{0,255}", host):
            raise ValueError("ssh host must be an explicit host or configured alias")
        if ssh.get("config") is not None and not absolute_path(ssh["config"]):
            raise ValueError("ssh config must be an absolute path")
    elif "ssh" in profile:
        raise ValueError("local transport cannot contain ssh settings")
    if "service" in profile:
        service = profile["service"]
        if not isinstance(service, dict) or set(service) - {"unit", "plan", "xdg_runtime_dir", "launcher", "launcher_sha256"}:
            raise ValueError("service accepts unit, plan, optional launcher identity and xdg_runtime_dir")
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.@-]*\.service", str(service.get("unit", ""))):
            raise ValueError("service unit must name one existing systemd user service")
        if not absolute_path(service.get("plan")):
            raise ValueError("service plan must be an absolute path")
        if service.get("xdg_runtime_dir") is not None and not absolute_path(service["xdg_runtime_dir"]):
            raise ValueError("xdg_runtime_dir must be an absolute path")
        if service.get("launcher") is not None and not absolute_path(service["launcher"]):
            raise ValueError("launcher must be an absolute path")
        if service.get("launcher_sha256") is not None and not re.fullmatch(r"[a-f0-9]{64}", str(service["launcher_sha256"])):
            raise ValueError("launcher_sha256 must be a SHA-256 hex digest")
    return profile


def read_profile(path):
    if path.stat().st_size > 131072:
        raise ValueError("profile is too large")
    return validate_profile(json.loads(path.read_text(encoding="utf-8")))


def write_profile(path, profile, *, expected=None):
    """Update only the selected private profile; detect edits during validation."""
    validate_profile(profile)
    if path.is_symlink():
        raise ValueError("profile must not be a symbolic link")
    if expected is None and path.exists():
        raise ValueError("profile exists; use configure or select a new profile path")
    if expected is not None and (not path.exists() or hashlib.sha256(path.read_bytes()).hexdigest() != expected):
        raise ValueError("profile changed during validation; reread it before configuring")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".scout-profile-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(profile, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def build_transport(profile, request):
    """Prepare argv and stdin data without invoking a shell on the client."""
    bridge = Path(__file__).with_name("scout_bridge.py")
    if profile["transport"] == "local":
        argv = [profile["python"], "-B", str(bridge)]
        payload = json.dumps(request, ensure_ascii=True)
    else:
        ssh = profile["ssh"]
        argv = ["ssh", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes", "-oConnectTimeout=10"]
        if ssh.get("config"):
            argv += ["-F", ssh["config"]]
        argv += [ssh["host"], shlex.join([profile["python"], "-B", "-"])]
        # Carry both program and request over stdin, not a long Windows command
        # line. repr encodes data as a Python string, never as executable fields.
        payload = "_SCOUT_REQUEST_JSON = " + repr(json.dumps(request, ensure_ascii=True)) + "\n"
        payload += "exec(compile(" + repr(bridge.read_text(encoding="utf-8")) + ", '<scout-bridge>', 'exec'))\n"
    return argv, payload


def decode_response(result, action):
    """Accept only the bridge envelope, not an arbitrary successful JSON reply."""
    try:
        response = json.loads(result.stdout)
        if not isinstance(response, dict) or type(response.get("ok")) is not bool:
            raise ValueError("response lacks a boolean bridge acknowledgement")
        if response["ok"]:
            response = response.get("result")
            if not isinstance(response, dict):
                raise ValueError("bridge result is not an object")
        else:
            response = {"state": "ERROR", "error": response.get("error", "BridgeError")}
    except (ValueError, TypeError):
        return {"state": "UNKNOWN", "action": action, "outcome_unknown": action in MUTATIONS,
                "error": "InvalidBridgeResponse", "transport_exit_code": result.returncode,
                "note": "Inspect the selected connection and same instance; no retry was attempted."}
    if result.returncode and "error" not in response:
        response = {"state": "UNKNOWN", "action": action, "outcome_unknown": action in MUTATIONS,
                    "error": "BridgeExit", "transport_exit_code": result.returncode}
    return response


def invoke(profile, action, **parameters):
    """Send one request; a missing acknowledgement never authorizes a replay."""
    validate_profile(profile)
    request = {name: profile[name] for name in ("python", "library", "root", "run_args", "service") if name in profile}
    request.update(parameters, action=action)
    argv, payload = build_transport(profile, request)
    try:
        result = subprocess.run(
            argv, input=payload, text=True, encoding="utf-8", capture_output=True,
            timeout=45, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"state": "UNKNOWN", "action": action, "outcome_unknown": action in MUTATIONS,
                "error": type(exc).__name__, "note": "Read the same instance before taking another action; this client does not retry."}
    return decode_response(result, action)


def successful(response):
    return "error" not in response and response.get("state") not in {"UNKNOWN", "ERROR"}


def replace_options(arguments, changes):
    arguments = list(arguments)
    for setting in changes:
        name, separator, value = setting.partition("=")
        name = name.replace("_", "-")
        # Keep the public setting neutral while older pinned Scout installations
        # still expect this interpreter option's original spelling on the wire.
        if name == "python":
            name = "kimi-python"
        if not separator or name not in OPTIONS | BOOL_OPTIONS:
            raise ValueError("--set requires a supported run option NAME=VALUE")
        flag = "--" + name
        aliases = {"--python", "--kimi-python"} if name == "kimi-python" else {flag}
        updated = []
        position = 0
        while position < len(arguments):
            arg = arguments[position]
            if arg in aliases:
                position += 1 if name in BOOL_OPTIONS else 2
            elif arg.partition("=")[0] in aliases and "=" in arg:
                position += 1
            else:
                updated.append(arg)
                position += 1
        if name in BOOL_OPTIONS:
            if value not in {"true", "false"}:
                raise ValueError("boolean run options require true or false")
            if value == "true":
                updated.append(flag)
        else:
            if not value or "\0" in value:
                raise ValueError("run option value must be nonempty")
            updated += [flag, value]
        arguments = updated
    return arguments


def configure(path, profile, *, args_file=None, changes=()):
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    current = invoke(profile, "configuration")
    if not successful(current):
        return current
    arguments = (json.loads(args_file.read_text(encoding="utf-8")) if args_file else current["run_args"])
    if not isinstance(arguments, list) or any(not isinstance(value, str) for value in arguments):
        raise ValueError("argument file must contain a JSON array of strings")
    arguments = replace_options(arguments, changes)
    desired = dict(profile, run_args=arguments)
    checked = invoke(desired, "validate")
    if not successful(checked):
        return checked
    if "service" in profile:
        # Remote plan is authoritative. No extra local copy of its run args is
        # written, so a connection timeout cannot create two differing configs.
        return invoke(desired, "configure", expected_plan_sha256=current["plan_sha256"])
    write_profile(path, desired, expected=digest)
    return {"state": "CONFIGURED", "applies_on": "next_start", "run_args": arguments,
            "note": "Saved only. No running process was restarted or hot-reloaded."}


def bind_profile(path, source, *, replace=False):
    """Validate an explicit connection before saving it; never discover/rebind.

Replacement compares the old bytes captured before remote validation. A changed
destination belongs to another edit and must not be overwritten by this result.
"""
    if path.is_symlink():
        raise ValueError("profile must not be a symbolic link")
    if not replace and path.exists():
        raise ValueError("profile exists; use bind --replace for an explicit connection replacement")
    expected = hashlib.sha256(path.read_bytes()).hexdigest() if replace else None
    profile = read_profile(source)
    result = invoke(profile, "validate")
    if not successful(result):
        return result
    write_profile(path, profile, expected=expected)
    return {"state": "BOUND", "profile": str(path.resolve()), "validation": result,
            "note": "Connection saved. No process or model request was started."}


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", type=Path, default=default_profile())
    commands = parser.add_subparsers(dest="action", required=True)
    bind = commands.add_parser("bind", help="validate and save an explicit instance connection; never start it")
    bind.add_argument("--from", dest="source", type=Path, required=True)
    bind.add_argument("--replace", action="store_true", help="explicitly replace an unchanged existing profile after validation")
    for name in ("status", "config", "validate", "init", "stop"):
        commands.add_parser(name)
    start = commands.add_parser("start")
    start.add_argument("--resume", action="store_true", help="explicitly clear this stopped instance's STOP before starting")
    change = commands.add_parser("configure", help="save next-start settings without restarting")
    change.add_argument("--args-json", type=Path)
    change.add_argument("--set", action="append", default=[],
                        help="run option NAME=VALUE, e.g. concurrency=2 or python=/path/to/python")
    observations = commands.add_parser("observations")
    observations.add_argument("--limit", type=int, default=8)
    observations.add_argument("--since", type=float)
    leads = commands.add_parser("leads")
    leads.add_argument("--limit", type=int, default=3)
    leads.add_argument("--repository", action="append")
    leads.add_argument("--source-id", action="append", help="restrict intake to retained source IDs")
    leads.add_argument("--exclude-source-id", action="append", help="preserve existing owner exclusions")
    leads.add_argument("--include-needs-context", action="store_true",
                       help="inspect one explicitly selected NEEDS_CONTEXT source under owner rules")
    inspect = commands.add_parser("inspect")
    inspect.add_argument("source_ids", nargs="+")
    job = commands.add_parser("job")
    job.add_argument("source_id")
    knowledge = commands.add_parser("knowledge")
    knowledge.add_argument("query")
    knowledge.add_argument("--limit", type=int, default=3)
    submit = commands.add_parser("submit", help="enqueue one reviewed public-source packet in this Scout")
    submit.add_argument("--packet", type=Path, required=True)
    return parser


def execute(args):
    """Route one parsed command, keeping local profile edits out of the bridge."""
    if args.action == "bind":
        return bind_profile(args.profile, args.source, replace=args.replace)
    profile = read_profile(args.profile)
    if args.action == "configure":
        if not args.args_json and not args.set:
            raise ValueError("configure requires --set or --args-json; config reads current settings")
        return configure(args.profile, profile, args_file=args.args_json, changes=args.set)
    parameters = {}
    if args.action == "start":
        parameters["resume"] = args.resume
    elif args.action == "observations":
        parameters = {"limit": args.limit, "since": args.since}
    elif args.action == "leads":
        parameters = {"limit": args.limit, "repositories": args.repository}
        if args.source_id is not None:
            parameters["source_ids"] = args.source_id
        if args.exclude_source_id is not None:
            parameters["exclude_source_ids"] = args.exclude_source_id
        if args.include_needs_context:
            parameters["include_needs_context"] = True
    elif args.action == "inspect":
        parameters["source_ids"] = args.source_ids
    elif args.action == "job":
        parameters["source_id"] = args.source_id
    elif args.action == "knowledge":
        parameters = {"query": args.query, "limit": args.limit}
    elif args.action == "submit":
        parameters["packet"] = json.loads(args.packet.read_text(encoding="utf-8"))
    return invoke(profile, "configuration" if args.action == "config" else args.action, **parameters)


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        result = execute(args)
        # ASCII-escaped JSON survives Windows pipe encodings without losing
        # Unicode data after JSON decoding by the caller.
        print(json.dumps(result, ensure_ascii=True, indent=2))
        return 0 if successful(result) else 2
    except (OSError, ValueError, KeyError) as exc:
        print(json.dumps({"state": "ERROR", "error": type(exc).__name__, "message": str(exc)}, ensure_ascii=True))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
