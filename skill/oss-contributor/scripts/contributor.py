#!/usr/bin/env python3
"""Route contribution tools and the Scout client, forwarding their arguments.

The launcher owns no investigation or service lifecycle. Those remain in the
selected helper and, for Scout commands, its explicitly bound installation.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import subprocess
import sys


COMMANDS = {"worklog": "worklog.py", "knowledge": "knowledge_notes.py"}


def tool_directory() -> Path:
    here = Path(__file__).resolve().parent
    # Exported skills contain these exact helpers beside this launcher. The
    # maintained source skill uses the helpers in its own repository checkout.
    if all((here / name).is_file() for name in COMMANDS.values()):
        return here
    if here.parent.name == "oss-contributor" and here.parent.parent.name == "skill":
        checkout_scripts = here.parent.parent.parent / "scripts"
        if all((checkout_scripts / name).is_file() for name in COMMANDS.values()):
            return checkout_scripts
    raise FileNotFoundError(
        "Missing bundled tools. Export the complete oss-contributor skill; "
        "copying only SKILL.md or this launcher is insufficient."
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="Arguments after the tool name are forwarded unchanged. No model, test or PR is run automatically.",
    )
    parser.add_argument("tool", choices=[*COMMANDS, "scout"])
    parser.add_argument("arguments", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    try:
        script = (Path(__file__).resolve().parent / "scout_client.py" if args.tool == "scout"
                  else tool_directory() / COMMANDS[args.tool])
        return subprocess.run([sys.executable, "-B", str(script), *args.arguments]).returncode
    except OSError as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    raise SystemExit(main())
