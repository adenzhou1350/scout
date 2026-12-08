"""Explicit Scout startup/preflight without rewriting an older entrypoint.

The owner supplies a private plan, a reviewed library and a fresh proof path.
No provisioning, restart, queue mutation, model call or credential read occurs
in preflight. This is trusted startup code, not an untrusted-code sandbox.
"""

import argparse
import hashlib
import importlib
import json
import os
from pathlib import Path
import re
import sys
import uuid


def launch(plan, *, preflight=False, proof_directory=None):
    library = Path(plan["library"]).resolve(strict=True)
    proof = Path(plan["proof"])
    if proof_directory is not None:
        directory = Path(proof_directory)
        if not directory.is_absolute() or not directory.is_dir():
            raise ValueError("supply an existing absolute proof directory")
        proof = directory / f"startup-{uuid.uuid4().hex}.json"
    if not proof.is_absolute() or proof.exists() or not proof.parent.is_dir():
        raise ValueError("supply a fresh absolute proof path in an existing directory")
    hashes = plan["source_sha256"]
    if (not isinstance(hashes, dict) or not 2 <= len(hashes) <= 256
            or not {"kimi_scout.py", "kimi_scout_research.py"} <= hashes.keys()
            or any(not isinstance(n, str) or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*\.py", n) is None
                   or not isinstance(h, str) or re.fullmatch(r"[0-9a-f]{64}", h) is None
                   for n, h in hashes.items())):
        raise ValueError("supply reviewed Python filenames and SHA256 values")
    argv = plan["argv"]
    if (not isinstance(argv, list) or not 1 <= len(argv) <= 256
            or any(not isinstance(a, str) or "\0" in a or len(a) > 4096 for a in argv)):
        raise ValueError("supply the reviewed Scout argument vector")
    http_backend = any(a == "--openai-backend-config" or a.startswith("--openai-backend-config=")
                       for a in argv)
    if http_backend and "scout_openai_backend.py" not in hashes:
        raise ValueError("HTTP backend requires its reviewed source hash")
    require_knowledge = plan.get("require_knowledge_library", False)
    if type(require_knowledge) is not bool:
        raise ValueError("require_knowledge_library must be a boolean")
    if require_knowledge and "knowledge_notes.py" not in hashes:
        raise ValueError("knowledge library requires its reviewed reader hash")

    def verify():
        for name, expected in hashes.items():
            if hashlib.sha256((library / name).read_bytes()).hexdigest() != expected:
                raise ValueError("source identity changed: " + name)

    verify()
    sys.path.insert(0, str(library))
    names = ("kimi_scout", "kimi_scout_research")
    if http_backend:
        names += ("scout_openai_backend",)
    if require_knowledge:
        names += ("knowledge_notes",)
    modules = {name: importlib.import_module(name) for name in names}
    for name, module in modules.items():
        if Path(module.__file__).resolve() != library / (name + ".py"):
            raise ValueError("module resolved outside reviewed library: " + name)
    check_args = getattr(modules["kimi_scout"], "validate_cli_args", None)
    cli_arguments_checked = callable(check_args)
    if cli_arguments_checked:
        check_args(argv)
    if http_backend:
        modules["scout_openai_backend"].check_http_backend_dependency()
    knowledge_library = None
    if require_knowledge:
        reader = modules["knowledge_notes"]
        try:
            inventory = reader.inventory()
        except (OSError, ValueError) as error:
            raise ValueError("required knowledge library unavailable") from error
        if not inventory["count"]:
            raise ValueError("required knowledge library is empty")
        content = {name: item["content_sha256"] for name, item in inventory["entries"].items()}
        knowledge_library = dict(
            directory=str(reader.DEFAULT_DIRECTORY.resolve()), count=inventory["count"],
            content_sha256=hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest(),
            scope="Observed default reader inventory, not an immutable snapshot or model consumption.",
        )
    verify()
    observed = dict(pid=os.getpid(), research_module=modules["kimi_scout_research"].__file__,
                    research_sha256=hashes["kimi_scout_research.py"],
                    module=modules["kimi_scout"].__file__, sha256=hashes["kimi_scout.py"],
                    source_sha256=hashes, argv=argv, preflight=preflight,
                    interpreter=sys.executable, http_backend_dependency_checked=http_backend,
                    cli_arguments_checked=cli_arguments_checked,
                    knowledge_library=knowledge_library,
                    scope="Verified imports, selected dependencies/data and intended argv; no provider request.",
                    startup_tool_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())
    with proof.open("x", encoding="utf8") as stream:
        json.dump(observed, stream, indent=2)
    if preflight:
        return 0
    token_path = plan.get("github_token_file")
    old_token = os.environ.get("GH_TOKEN")
    try:
        if token_path is not None:
            os.environ["GH_TOKEN"] = Path(token_path).read_text().strip()
        return modules["kimi_scout"].main(argv)
    finally:
        if old_token is None:
            os.environ.pop("GH_TOKEN", None)
        else:
            os.environ["GH_TOKEN"] = old_token


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--preflight", action="store_true")
    parser.add_argument(
        "--proof-directory", type=Path,
        help="write a fresh startup proof per invocation in this existing directory",
    )
    args = parser.parse_args()
    return launch(
        json.loads(args.plan.read_text(encoding="utf8")),
        preflight=args.preflight, proof_directory=args.proof_directory,
    )


if __name__ == "__main__":
    raise SystemExit(main())
