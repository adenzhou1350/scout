"""Read the direct chain before reopening an explicitly named Scout source.

This is metadata inspection, not selection, execution or a verdict. It never
creates databases, fetches source, calls a model or changes a queue.
"""

import argparse
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path


def _followup_marker(db, identity, raw_packet):
    """Observe explicit current-chain metadata; do not infer old stop reasons."""
    if not isinstance(raw_packet, str) or len(raw_packet.encode()) > 262144:
        return None
    try:
        packet = json.loads(raw_packet)
    except ValueError:
        return None
    if not isinstance(packet, dict):
        return None
    repo, research = packet.get("repo"), packet.get("research")
    if not (isinstance(repo, str) and re.fullmatch(r"[\w.-]+/[\w.-]+", repo)
            and isinstance(research, dict)):
        return None
    depth = research.get("depth", 0)
    root = research.get("root_job_id") or identity
    if type(depth) is not int or not 0 <= depth < 2 or not isinstance(root, str) or len(root) > 128:
        return None
    number = packet.get("focus_issue")
    chain = (f"issue:{repo}:{number}"
             if type(number) is int and number > 0 and research.get("owner_wait_reopened") is not True
             else root)
    key = f"followup:{chain}:{depth + 1}"
    row = db.execute("SELECT job FROM research_seen WHERE key=?", (key,)).fetchone()
    job = None
    if row and isinstance(row[0], str) and re.fullmatch(r"[0-9a-f]{24}", row[0]):
        linked = db.execute("SELECT state FROM jobs WHERE id=?", (row[0],)).fetchone()
        job = {"id": row[0], "state": linked[0]} if linked else None
    return {"key": key, "recorded": row is not None, "linked_source_job": job}


def inspect_sources(root, source_ids):
    if (not isinstance(source_ids, (list, tuple)) or not 1 <= len(source_ids) <= 100
            or any(not isinstance(s, str) or not s or len(s) > 128 for s in source_ids)):
        raise ValueError("supply 1..100 explicit source IDs, each at most 128 characters")
    root = Path(root).resolve()
    database = root / "scout.sqlite"
    # mode=ro also protects a missing path; is_file gives a useful early error.
    if not database.is_file():
        raise ValueError("existing Scout database required")
    records = []
    parent = "CASE WHEN json_valid(packet) THEN json_extract(packet,'$.research.parent_job_id') END"
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        has_seen = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='research_seen'"
        ).fetchone() is not None
        for identity in dict.fromkeys(source_ids):
            row = db.execute(
                "SELECT state, CASE WHEN length(packet)<=262144 THEN packet END FROM jobs WHERE id=?",
                (identity,),
            ).fetchone()
            count, nonfailed = db.execute(
                f"SELECT count(*),coalesce(sum(state!='FAILED'),0) FROM jobs WHERE {parent}=?",
                (identity,),
            ).fetchone()
            children = db.execute(
                f"SELECT id,state FROM jobs WHERE {parent}=? ORDER BY finished DESC,id LIMIT 32",
                (identity,),
            ).fetchall()
            records.append({
                "source_id": identity, "state": row[0] if row else None,
                "direct_followup_count": count,
                "has_nonfailed_direct_followup": bool(nonfailed),
                "direct_followups": [{"id": key, "state": state} for key, state in children],
                "followups_truncated": count > len(children), "delivery": [],
                "followup_marker": _followup_marker(db, identity, row[1]) if row and has_seen else None,
            })
    delivery = root / "delivery" / "delivery.sqlite"
    if delivery.is_file():
        with closing(sqlite3.connect(delivery.as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("PRAGMA query_only=ON")
            for record in records:
                rows = db.execute(
                    "SELECT id,state FROM delivery WHERE source_job_id=? ORDER BY id",
                    (record["source_id"],),
                ).fetchall()
                record["delivery"] = [{"id": key, "state": state} for key, state in rows]
    return {
        "records": records,
        "boundary": "Direct-chain metadata only. Use select_leads for actual eligibility; "
                    "markers/linked evidence are not direct children, stop reasons or native verdicts. "
                    "A missing/null link is unknown; a NO_LEAD child is not a native no-bug verdict. "
                    "No queue changes or model calls.",
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("source_ids", nargs="+")
    args = parser.parse_args(argv)
    print(json.dumps(inspect_sources(args.root, args.source_ids), ensure_ascii=False))


if __name__ == "__main__":
    main()
