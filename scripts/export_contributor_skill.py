#!/usr/bin/env python3
"""Export this repository's self-contained contributor skill to a fresh directory.

Only the repository license and skill/oss-contributor files are exported.
Scout's own knowledge library and private runtime remain separate.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess


ROOT = Path(__file__).resolve().parents[1]
SOURCE_PROJECT = "https://github.com/adenzhou1350/scout"
SKILL_DIRECTORY = "skill/oss-contributor"
SKILL_FILES = (
    "SKILL.md",
    "agents/openai.yaml",
    "scripts/contributor.py",
    "scripts/scout_client.py",
    "scripts/scout_bridge.py",
    "references/evidence.md",
    "references/tools.md",
    "references/scout.md",
    "references/cpu-example.md",
    "references/architecture.md",
    "assets/cpu-example/buffer_writer.py",
    "assets/cpu-example/test_buffer_writer.py",
    "scripts/worklog.py",
    "scripts/knowledge_notes.py",
    "knowledge/README.md",
)


def source_bytes(root: Path, relative: str) -> bytes:
    """Read only regular files inside the selected checkout, never linked assets."""
    path = root / relative
    if not path.resolve().is_relative_to(root):
        raise ValueError(f"source escapes the checkout: {relative}")
    current = path
    while current != root:
        if current.is_symlink():
            raise ValueError(f"linked source is not exportable: {relative}")
        current = current.parent
    if not path.is_file():
        raise ValueError(f"required source file is missing: {relative}")
    return path.read_bytes()


def source_revision(root: Path) -> str | None:
    # Collect no remote URLs, configuration values, or status paths. Ignore
    # ambient Git routing so this probe describes only the selected checkout.
    environment = {
        key: value for key, value in os.environ.items()
        if not key.upper().startswith("GIT_")
    }
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--show-toplevel", "--verify", "HEAD"],
            capture_output=True, text=True, timeout=5, env=environment,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    lines = result.stdout.strip().splitlines()
    if (result.returncode == 0 and len(lines) == 2
            and Path(lines[0]).resolve() == root.resolve()
            and re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", lines[1])):
        return lines[1]
    return None


def export_skill(source_root: Path, destination: Path) -> dict:
    root = source_root.expanduser().resolve()
    destination = destination.expanduser().absolute()
    if destination.exists() or destination.is_symlink():
        raise ValueError("destination already exists; choose a fresh directory")
    mappings = [("LICENSE", "LICENSE")]
    mappings.extend((f"{SKILL_DIRECTORY}/{name}", name) for name in SKILL_FILES)
    lessons = sorted((root / SKILL_DIRECTORY / "knowledge/lessons").glob("*.json"))
    if not lessons:
        raise ValueError("skill has no knowledge/lessons JSON files")
    mappings.extend(
        (f"{SKILL_DIRECTORY}/knowledge/lessons/{path.name}", f"knowledge/lessons/{path.name}")
        for path in lessons
    )
    # Snapshot before creating the destination. Missing inputs cannot leave a
    # seemingly usable partial skill, and each hash describes the bytes copied.
    files = [
        (source, target, source_bytes(root, source)) for source, target in mappings
    ]
    revision = source_revision(root)
    note = [
        "# Bundle source",
        "",
        f"Source project: {SOURCE_PROJECT}",
        f"Git HEAD observed at export: `{revision}`" if revision else
        "Git HEAD observed at export: unavailable (Git or checkout HEAD unavailable).",
        "",
        "This bundle copies exact local working-tree bytes, including modified or",
        "untracked files. It is not an export of HEAD; the revision above is context",
        "only. The SHA-256 values below identify the actual bundled files.",
        "The repository license is included unchanged as LICENSE; existing file-level notices are retained.",
        "",
        "Only the repository LICENSE, listed files under skill/oss-contributor and",
        "its own lesson JSON files are included. Scout's root-level knowledge library, runtime records,",
        "caches, private execution",
        "configuration, the Scout engine and hardware tools are not bundled.",
        "The included Scout bridge operates an explicitly configured external instance.",
        "SOURCE.md is this generated note and is excluded from its own hash list.",
        "",
        "| Bundled file | Source-relative file | SHA-256 |",
        "| --- | --- | --- |",
    ]
    for source, target, data in files:
        note.append(f"| `{target}` | `{source}` | `{hashlib.sha256(data).hexdigest()}` |")
    # mkdir is also the final no-overwrite guard if another writer created it
    # while inputs were read. Never delete or recursively replace a destination.
    destination.mkdir(parents=True, exist_ok=False)
    for _, target, data in files:
        if target == "SKILL.md":
            continue
        path = destination / target
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as stream:
            stream.write(data)
    with (destination / "SOURCE.md").open("x", encoding="utf-8", newline="\n") as stream:
        stream.write("\n".join(note) + "\n")
    # Publish the discoverable entry only after the other files were written.
    entry = next(data for _, target, data in files if target == "SKILL.md")
    with (destination / "SKILL.md").open("xb") as stream:
        stream.write(entry)
    return {
        "destination": str(destination),
        "files": len(files) + 1,
        "lessons": len(lessons),
        "source_revision": revision,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dest", type=Path, required=True, help="fresh destination skill directory")
    parser.add_argument("--source-root", type=Path, default=ROOT, help="source checkout; defaults to this script's repository")
    args = parser.parse_args(argv)
    try:
        result = export_skill(args.source_root, args.dest)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
