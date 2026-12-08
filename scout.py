#!/usr/bin/env python3
"""Scout command-line entry: queue operations and the read-only dashboard."""

from pathlib import Path
import sys


def main(argv=None):
    arguments = list(sys.argv[1:] if argv is None else argv)
    # Keep one public entry while existing deployments retain their pinned
    # module names. The controller still owns parsing, queues and model calls.
    scripts = str(Path(__file__).resolve().parent / "scripts")
    original_path = sys.path[:]
    sys.path.insert(0, scripts)
    try:
        if arguments[:1] == ["dashboard"]:
            from kimi_scout_dashboard import main as dashboard_main

            return dashboard_main(arguments[1:], prog="scout.py dashboard")
        from kimi_scout import main as controller_main

        return controller_main(arguments)
    finally:
        sys.path[:] = original_path


if __name__ == "__main__":
    raise SystemExit(main())
