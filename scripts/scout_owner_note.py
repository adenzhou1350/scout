"""Look up source history and write explicit advice through Scout's bounded reader.

Single-writer local operation, not publication, job mutation or a quality gate.
"""

import argparse
import hashlib
import json
import os
import re
import sqlite3
import tempfile
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

import scout_publication_context as memory

FIELDS = {"repo", "prior_hypothesis", "source_url", "reason", "reopen_when", "evidence_url"}
BOUNDARY = (
    "Stored/projected advisory context only; no model call, job mutation, "
    "publication, suppression, qualification or measured discovery benefit."
)


def canonical_source(url, repo):
    """Accept an exact public raw/blob file URL, never a branch or fork alias."""
    if not isinstance(url, str) or len(url) > 2048 or any(c.isspace() for c in url):
        raise ValueError("source_url must be an exact same-repository GitHub file URL")
    try:
        parsed = urlsplit(url)
        parts = parsed.path.strip("/").split("/")
        if parsed.scheme != "https" or parsed.query or parsed.username or parsed.password:
            raise ValueError
        if parsed.netloc == "raw.githubusercontent.com" and not parsed.fragment:
            owner, project, revision, *path = parts
        elif parsed.netloc == "github.com" and len(parts) >= 5 and parts[2] == "blob":
            owner, project, _, revision, *path = parts
            if parsed.fragment and not re.fullmatch(r"L[1-9][0-9]*(?:-L[1-9][0-9]*)?", parsed.fragment):
                raise ValueError
        else:
            raise ValueError
        if (
            (owner + "/" + project).casefold() != repo.casefold()
            or not re.fullmatch(r"[0-9a-f]{40}", revision)
            or not path
            or any(not part or part in {".", ".."} or "\\" in part or "%" in part for part in path)
            or len("/".join(path)) > 256
        ):
            raise ValueError
    except (ValueError, AttributeError):
        raise ValueError("source_url needs HTTPS, this repository, a 40-hex commit and a safe full file path") from None
    return f"https://raw.githubusercontent.com/{owner}/{project}/{revision}/{'/'.join(path)}"


def validate_note(note):
    if not isinstance(note, dict) or set(note) != FIELDS:
        raise ValueError("note requires exactly " + ", ".join(sorted(FIELDS)))
    repo = note["repo"]
    if memory.owner_source_note_path(Path.cwd(), repo) is None:
        raise ValueError("repo must be owner/repository")
    for key, limit in (("prior_hypothesis", 200), ("reason", 1000), ("reopen_when", 1000)):
        value = note[key]
        if not isinstance(value, str) or not 0 < len(value.strip()) <= limit:
            raise ValueError(f"{key} must contain 1..{limit} characters")
        if memory.contains_local_artifact_path(value):
            raise ValueError(f"{key} contains a recognizable private artifact path")
    match = memory.advisory_evidence_match(note["evidence_url"])
    if not match or match[1].casefold() != repo.casefold():
        raise ValueError("evidence_url must be a supported same-repository public blob/commit/issue/PR/discussion URL or comment/review permalink; a personal fork is not that repository")
    result = {**note, "source_url": canonical_source(note["source_url"], repo)}
    # Test the deployed reader's actual rules, not a duplicate schema alone.
    with tempfile.TemporaryDirectory(prefix="scout-note-check-") as stage:
        path = memory.owner_source_note_path(stage, repo)
        path.parent.mkdir()
        path.write_text(json.dumps([result]), encoding="utf-8")
        if len(memory.owner_note_rows(stage, repo)) != 1:
            raise ValueError("note is not admitted by this Scout reader")
    return result


def snapshot(path):
    if path.parent.is_symlink() or path.is_symlink():
        raise ValueError("owner feedback file/directory must not be a symlink")
    if not path.exists():
        return b""
    if not path.is_file():
        raise ValueError("owner feedback path must be a regular file")
    with path.open("rb") as stream:
        raw = stream.read(memory.OWNER_NOTE_LIMIT_BYTES + 1)
    if len(raw) > memory.OWNER_NOTE_LIMIT_BYTES:
        raise ValueError("existing feedback exceeds the reader's 64 KiB cap; preserved")
    return raw


def write_note(root, note, *, expected_sha256=None):
    note = validate_note(note)
    root = Path(root)
    if root.is_symlink() or not root.is_dir():
        raise ValueError("root must be an existing nonsymlink Scout directory")
    root = root.resolve()
    target = memory.owner_source_note_path(root, note["repo"])
    before = snapshot(target)
    before_sha = hashlib.sha256(before).hexdigest()
    if expected_sha256 is not None and expected_sha256 != before_sha:
        raise ValueError("feedback snapshot changed; read the current file before updating")
    try:
        notes = json.loads(before) if target.exists() else []
        if not isinstance(notes, list):
            raise ValueError
    except (ValueError, RecursionError):
        raise ValueError("existing feedback is malformed; preserved") from None
    # Replace only this hypothesis+file, including an older source revision.
    wanted = memory.source_paths([{"url": note["source_url"]}], note["repo"])
    def same_key(row):
        return (
            isinstance(row, dict) and row.get("repo") == note["repo"]
            and row.get("prior_hypothesis") == note["prior_hypothesis"]
            and memory.source_paths([{"url": row.get("source_url")}], note["repo"]) == wanted
        )
    matching = [row for row in notes if same_key(row)]
    # Exact repeat is byte-for-byte idempotent; don't reformat or reset recency.
    unchanged = matching == [note]
    updated = notes if unchanged else [row for row in notes if not same_key(row)] + [note]
    after = before if unchanged else (json.dumps(updated, ensure_ascii=False, indent=2) + "\n").encode()
    if len(after) > memory.OWNER_NOTE_LIMIT_BYTES:
        raise ValueError("update would exceed the reader's 64 KiB cap; nothing pruned; use --indexed for path-scoped storage")
    # Validate the complete proposed file and expose the real 350-char projection.
    with tempfile.TemporaryDirectory(prefix="scout-note-projection-") as stage:
        staged = memory.owner_source_note_path(stage, note["repo"])
        staged.parent.mkdir()
        staged.write_bytes(after)
        context = memory.owner_deferral_context(stage, note["repo"], [{"url": note["source_url"]}], prior_analysis=json.dumps({"title": note["prior_hypothesis"]}))
        projected = next((item for item in (context or {}).get("items", []) if item["prior_hypothesis"] == note["prior_hypothesis"] and item["reason"] == note["reason"][:350] and item["reopen_when"] == note["reopen_when"][:350]), None)
        if projected is None:
            raise ValueError("note is outside the reader's current context window; no write performed")
    if snapshot(target) != before:
        raise ValueError("feedback changed during validation; no write performed")
    if not unchanged:
        target.parent.mkdir(exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".reviewed-note-", suffix=".tmp", delete=False) as stream:
            stream.write(after)
            temporary = Path(stream.name)
        try:
            if snapshot(target) != before:
                raise ValueError("feedback changed before replacement; no write performed")
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
    current = memory.owner_deferral_context(root, note["repo"], [{"url": note["source_url"]}], prior_analysis=json.dumps({"title": note["prior_hypothesis"]}))
    visible = next((item for item in (current or {}).get("items", []) if item == projected), None)
    return dict(status="UNCHANGED" if unchanged else "STORED", sha256=hashlib.sha256(after).hexdigest(), source_url=note["source_url"], projection=visible, context_status="SELECTED_NOW" if visible else "NOT_SELECTED_NOW", boundary=BOUNDARY)


def _store_indexed_note(root, note, expected_sha256=None):
    """One transaction replaces only the same repository/file/hypothesis key."""
    target = memory.owner_note_index_path(root)
    if target.is_symlink() or (target.exists() and not target.is_file()):
        raise ValueError("owner feedback index must be a regular nonsymlink file")
    existed = target.exists()
    raw = json.dumps(note, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if len(raw.encode()) > memory.OWNER_INDEX_NOTE_LIMIT_BYTES:
        raise ValueError("indexed note exceeds 16 KiB")
    key = (note["repo"], next(iter(memory.source_paths(
        [{"url": note["source_url"]}], note["repo"]))), note["prior_hypothesis"])
    with closing(sqlite3.connect(target, timeout=0.1)) as db:
        try:
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if existed and version != 1:
                raise ValueError("unknown owner feedback index schema; preserved")
            if not existed:
                db.execute("CREATE TABLE owner_notes (repo TEXT NOT NULL, source_path TEXT NOT NULL, "
                           "hypothesis TEXT NOT NULL, revision INTEGER NOT NULL, note TEXT NOT NULL, "
                           "PRIMARY KEY(repo,source_path,hypothesis))")
                db.execute("CREATE INDEX owner_notes_path ON owner_notes(repo,source_path,revision DESC)")
                db.execute("CREATE INDEX owner_notes_repo ON owner_notes(repo,revision DESC)")
                db.execute("CREATE INDEX owner_notes_revision ON owner_notes(revision DESC)")
                db.execute("PRAGMA user_version=1")
            row = db.execute("SELECT note FROM owner_notes WHERE repo=? AND source_path=? AND hypothesis=?", key).fetchone()
            if row and not isinstance(row[0], str):
                raise ValueError("indexed note is malformed; preserved")
            before = row[0].encode() if row else b""
            if expected_sha256 is not None and hashlib.sha256(before).hexdigest() != expected_sha256:
                raise ValueError("indexed note snapshot changed; read this note before updating")
            unchanged = before == raw.encode()
            if not unchanged:
                revision = db.execute("SELECT coalesce(max(revision),0)+1 FROM owner_notes").fetchone()[0]
                db.execute("INSERT INTO owner_notes VALUES (?,?,?,?,?) ON CONFLICT(repo,source_path,hypothesis) "
                           "DO UPDATE SET revision=excluded.revision,note=excluded.note", (*key, revision, raw))
            db.commit()
        except BaseException:
            db.rollback()
            raise
    return dict(status="UNCHANGED" if unchanged else "STORED",
                sha256=hashlib.sha256(raw.encode()).hexdigest())


def indexed_projection(root, note):
    context = memory.owner_deferral_context(
        root, note["repo"], [{"url": note["source_url"]}],
        prior_analysis=json.dumps({"title": note["prior_hypothesis"]}))
    return next((item for item in (context or {}).get("items", [])
                 if item["prior_hypothesis"] == note["prior_hypothesis"]
                 and item["reason"] == note["reason"][:350]
                 and item["reopen_when"] == note["reopen_when"][:350]
                 and item["evidence_url"] == note["evidence_url"]), None)


def write_indexed_note(root, note, *, expected_sha256=None):
    """Explicit scalable writer; legacy files and raw jobs are never modified.

    expected_sha256 binds this logical note's canonical bytes, not the database
    or legacy repository file. An absent indexed note hashes as empty bytes.
    """
    note = validate_note(note)
    root = Path(root)
    if root.is_symlink() or not root.is_dir():
        raise ValueError("root must be an existing nonsymlink Scout directory")
    root = root.resolve()
    with tempfile.TemporaryDirectory(prefix="scout-indexed-note-check-") as stage:
        _store_indexed_note(stage, note)
        if indexed_projection(stage, note) is None:
            raise ValueError("note is not projected by the indexed Scout reader; no write performed")
    result = _store_indexed_note(root, note, expected_sha256)
    projected = indexed_projection(root, note)
    return dict(**result, storage="indexed", source_url=note["source_url"],
                projection=projected,
                context_status="SELECTED_NOW" if projected else "NOT_SELECTED_NOW",
                boundary=BOUNDARY)


def source_job_projection(root, note, source_job_id):
    """Read one retained job through the actual owner-context reader; never write.

    Match select_leads' sources/title query, without selecting, staging or
    replaying a job. A note's own-file self-check is a different observation.
    Unsupported/missing input is an error, not a negative retrieval result.
    """
    if not isinstance(source_job_id, str) or not re.fullmatch(r"[0-9a-f]{24}", source_job_id):
        raise ValueError("source job needs an explicit 24-character lowercase hex id")
    note = validate_note(note)
    root = Path(root)
    if root.is_symlink() or not root.is_dir():
        raise ValueError("root must be an existing nonsymlink Scout directory")
    database = root.resolve() / "scout.sqlite"
    if database.is_symlink() or not database.is_file():
        raise ValueError("source database must be an existing regular file")
    limit = 256 * 1024
    query = "SELECT state,substr(packet,1,?),substr(result,1,?) FROM jobs WHERE id=?"
    arguments = (limit + 1, limit + 1, source_job_id)
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=0.1)) as db:
        deadline = time.monotonic() + 1
        db.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
        raw = db.execute(query, arguments).fetchone()
        if raw is None:
            raise ValueError("source job does not exist")
        if any(not isinstance(value, str) or len(value.encode("utf-8")) > limit for value in raw):
            raise ValueError("source job has missing or oversized stored inputs")
        packet, result = json.loads(raw[1]), json.loads(raw[2])
        analysis = result.get("analysis") if isinstance(result, dict) else None
        if (not isinstance(packet, dict) or packet.get("repo") != note["repo"]
                or not isinstance(packet.get("sources"), list)
                or not isinstance(analysis, dict)):
            raise ValueError("source job lacks a supported same-repository packet/analysis envelope")
        context = memory.owner_deferral_context(
            root, note["repo"], packet["sources"],
            prior_analysis=json.dumps({"title": analysis.get("title")}, ensure_ascii=False),
        )
        if db.execute(query, arguments).fetchone() != raw:
            raise ValueError("source job changed during readback; no retrieval claim")
    wanted = memory.source_paths([{"url": note["source_url"]}], note["repo"])
    projected = next((item for item in (context or {}).get("items", [])
                      if wanted.issubset(set(item.get("source_paths", [])))
                      and item.get("prior_hypothesis") == note["prior_hypothesis"]
                      and item.get("reason") == note["reason"][:350]
                      and item.get("reopen_when") == note["reopen_when"][:350]
                      and item.get("evidence_url") == note["evidence_url"]), None)
    return {
        "status": "NOTE_SELECTED_FOR_SOURCE_JOB" if projected else "NOTE_NOT_SELECTED_FOR_SOURCE_JOB",
        "source_job_id": source_job_id, "source_state": raw[0], "source_count": len(packet["sources"]),
        "source_job_sha256": hashlib.sha256(json.dumps(list(raw), separators=(",", ":")).encode()).hexdigest(),
        "projection": projected, "context": context,
        "boundary": "Current bounded source/title projection only; not full-note/model consumption, "
                    "job mutation, suppression, source qualification or measured discovery benefit.",
    }


def lookup_source_context(root, repo, source_urls, *, title=None):
    """Read existing publication/advice context before drafting another note.

    This accepts pinned public source URLs, not a new finding or execution plan.
    It uses the same bounded readers as delivery and never writes a note.
    """
    root = Path(root)
    if root.is_symlink() or not root.is_dir():
        raise ValueError("root must be an existing nonsymlink Scout directory")
    if memory.owner_source_note_path(root, repo) is None:
        raise ValueError("repo must be owner/repository")
    if (
        not isinstance(source_urls, (list, tuple))
        or not 1 <= len(source_urls) <= memory.OWNER_INDEX_PATH_LIMIT
    ):
        raise ValueError("lookup requires 1..8 pinned source URLs")
    if title is not None and (
        not isinstance(title, str) or not 0 < len(title.strip()) <= 200
    ):
        raise ValueError("title must contain 1..200 characters")
    urls = list(dict.fromkeys(canonical_source(url, repo) for url in source_urls))
    sources = [{"url": url} for url in urls]
    return {
        "repo": repo,
        "source_urls": urls,
        "owner_publications": memory.publication_context(root, repo, sources),
        "owner_deferrals": memory.owner_deferral_context(
            root, repo, sources,
            prior_analysis=json.dumps({"title": title}, ensure_ascii=False) if title else None,
        ),
        "boundary": (
            "Bounded historical lookup only; not exhaustive history, current PR state "
            "or independent native proof. No source fetch, model call, note/job write, "
            "suppression, execution or publication."
        ),
    }


def lookup_indexed_evidence_context(root, repo, evidence_url):
    """Read up to three canonical indexed notes for one exact public link.

    This owner-only lookup neither changes normal prompt selection nor reads
    legacy JSON, whose old evidence could have been superseded in the index.
    """
    root = Path(root)
    if root.is_symlink() or not root.is_dir():
        raise ValueError("root must be an existing nonsymlink Scout directory")
    match = memory.advisory_evidence_match(evidence_url) if (
        isinstance(evidence_url, str) and len(evidence_url) <= 2048
    ) else None
    if (memory.owner_source_note_path(root, repo) is None or not match
            or match[1].casefold() != repo.casefold()):
        raise ValueError("evidence needs an exact supported same-repository public URL")
    notes = [note for note in memory.indexed_owner_notes(
        root, repo, evidence_url=evidence_url
    ) if memory.valid_owner_note(note, repo) and note["evidence_url"] == evidence_url]
    return {
        "repo": repo, "evidence_url": evidence_url, "notes": notes[:3],
        "exhaustive": False,
        "boundary": (
            "Up to three canonical indexed notes from the existing bounded reader; "
            "legacy JSON, delivery history and live GitHub are not queried. Missing "
            "or unavailable history does not prove absent work. No model call, "
            "write, source/CI qualification, suppression or measured discovery benefit."
        ),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True)
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--note", type=Path, help="Existing six-field JSON note")
    inputs.add_argument("--lookup-source", action="append", metavar="URL",
                        help="Read-only history lookup for 1..8 pinned source URLs; repeat for callers/tests")
    inputs.add_argument("--lookup-evidence", metavar="URL",
                        help="Read up to three indexed notes for one exact same-repository public evidence URL")
    parser.add_argument("--repo", help="owner/repository for either read-only lookup")
    parser.add_argument("--title", help="Optional lookup title; relevance hint, not a verdict")
    parser.add_argument("--expected-sha256", help="Optional snapshot hash; missing target hashes as empty bytes")
    parser.add_argument("--indexed", action="store_true", help="Path-scoped SQLite storage; snapshot hash binds this note, not legacy JSON")
    parser.add_argument("--readback-source-job", metavar="JOB_ID",
                        help="Read-only check of the current note projection for this retained job; do not store")
    args = parser.parse_args(argv)
    if args.lookup_evidence is not None:
        if args.repo is None:
            parser.error("--lookup-evidence requires --repo")
        if (args.title is not None or args.indexed or args.expected_sha256 is not None
                or args.readback_source_job is not None):
            parser.error("evidence lookup cannot be combined with source-title or note options")
        try:
            result = lookup_indexed_evidence_context(args.root, args.repo, args.lookup_evidence)
        except (OSError, ValueError, RecursionError, sqlite3.Error) as error:
            parser.exit(2, f"evidence lookup rejected: {error}\n")
        print(json.dumps(result, ensure_ascii=False))
        return
    if args.lookup_source is not None:
        if args.repo is None:
            parser.error("--lookup-source requires --repo")
        if args.indexed or args.expected_sha256 is not None or args.readback_source_job is not None:
            parser.error("source lookup cannot be combined with note write/readback options")
        try:
            result = lookup_source_context(args.root, args.repo, args.lookup_source, title=args.title)
        except (OSError, ValueError, RecursionError, sqlite3.Error) as error:
            parser.exit(2, f"source lookup rejected: {error}\n")
        print(json.dumps(result, ensure_ascii=False))
        return
    if args.repo is not None or args.title is not None:
        parser.error("--repo/--title require --lookup-source")
    if args.readback_source_job is not None and (args.indexed or args.expected_sha256 is not None):
        parser.error("source-job readback cannot be combined with write-only options")
    try:
        with args.note.open("rb") as stream:
            raw = stream.read(memory.OWNER_NOTE_LIMIT_BYTES + 1)
        if len(raw) > memory.OWNER_NOTE_LIMIT_BYTES:
            raise ValueError("input note exceeds 64 KiB")
        if args.readback_source_job is not None:
            result = source_job_projection(args.root, json.loads(raw), args.readback_source_job)
        else:
            write = write_indexed_note if args.indexed else write_note
            result = write(args.root, json.loads(raw), expected_sha256=args.expected_sha256)
    except (OSError, ValueError, RecursionError, sqlite3.Error) as error:
        parser.exit(2, f"owner note rejected: {error}\n")
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
